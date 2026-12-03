"""The prompts must offer the account tools, not the retired button-only calendar or Moodle integration."""


def test_root_exposes_shared_api_and_the_search_tool():
    from langchain_core.messages import AIMessage, HumanMessage
    from pydantic import SecretStr

    from catix.agent.core import build_agent
    from catix.agent.tools import AgentContext
    from tests.test_roles import ScriptedModel

    bound = []

    class RecordingModel(ScriptedModel):
        def bind_tools(self, tools, **kwargs):
            bound.append({tool.name for tool in tools})
            return self

    for context in (AgentContext(), AgentContext(innohassle_token=SecretStr("synthetic"), innohassle_id="u1")):
        graph = build_agent(RecordingModel(responses=[AIMessage(content="Привет!")]), guardrail=False)
        graph.invoke({"messages": [HumanMessage("Привет!")]},
                     {"configurable": {"thread_id": "no-account-helper"}}, context=context)
        assert not {name for name in bound[-1] if name.startswith("ask_")}
        assert {"search", "read_wiki", "read_chats", "search_api_tools", "call_api_tool"} <= bound[-1]
