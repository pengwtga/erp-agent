"""Orchestration adapters: hand-written loop (default) and a LangGraph one.

Both call the same run_turn/resume and the same tools/guards. LangGraph only
owns the interrupt/resume control flow; business state stays in runs/local_approvals.
"""
from agent.loop import create_session, resume as loop_resume, run_turn


class HandWrittenOrchestrator:
    def start(self, message):
        sid = create_session()
        return {"session_id": sid, **run_turn(sid, message)}

    def resume(self, session_id, approved):
        return loop_resume(session_id, approved)


class LangGraphOrchestrator:
    def __init__(self):
        from typing import TypedDict
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Command, interrupt

        self._Command = Command

        class State(TypedDict, total=False):
            session_id: str
            message: str
            result: dict
            decision: dict

        def run_node(state):
            return {"result": run_turn(state["session_id"], state["message"])}

        def approval_node(state):
            r = state.get("result") or {}
            decision = interrupt({"approval_id": r.get("approval_id"),
                                  "status": r.get("status")})
            return {"decision": decision or {}}

        def approve_node(state):
            return {"result": loop_resume(state["session_id"], True)}

        def reject_node(state):
            return {"result": loop_resume(state["session_id"], False)}

        def route(state):
            r = state.get("result") or {}
            return "wait" if r.get("status") == "awaiting_approval" else "end"

        def after_decision(state):
            return "approve" if (state.get("decision") or {}).get("approved") else "reject"

        g = StateGraph(State)
        g.add_node("run", run_node)
        g.add_node("approval", approval_node)
        g.add_node("approve", approve_node)
        g.add_node("reject", reject_node)
        g.add_edge(START, "run")
        g.add_conditional_edges("run", route, {"wait": "approval", "end": END})
        g.add_conditional_edges("approval", after_decision, {"approve": "approve", "reject": "reject"})
        g.add_conditional_edges("approve", route, {"wait": "approval", "end": END})
        g.add_edge("reject", END)
        self.graph = g.compile(checkpointer=InMemorySaver())

    def _config(self, session_id):
        return {"configurable": {"thread_id": session_id}}

    def _out(self, session_id, fallback=None):
        values = self.graph.get_state(self._config(session_id)).values
        return {"session_id": session_id, **(values.get("result") or fallback or {})}

    def start(self, message):
        sid = create_session()
        self.graph.invoke({"session_id": sid, "message": message}, self._config(sid))
        return self._out(sid)

    def resume(self, session_id, approved):
        self.graph.invoke(self._Command(resume={"approved": approved}), self._config(session_id))
        return self._out(session_id)
