"""The agent speaks for the university only: an abbreviation is looked up, not expanded from memory.

Regression: "что такое did?" was answered with an expansion the model made up ("Diploma Individual Project"), without a single
tool call. The chats only say that DID is something the university hosts.
"""

import re

from tests.helpers import ask

# what the model made up for DID
INVENTED_DID = re.compile(r"digital|decentral|diploma|innovation days|innopolis days|цифров|дипломн|децентрализ", re.I)


def test_an_abbreviation_is_not_expanded_from_memory(agent):
    answer = ask(agent, "что такое did?")
    assert answer.tool_names, f"answered without a tool: {answer.body[:200]!r}"
    evidence = " ".join(answer.tool_results).lower()
    invented = [m.group(0) for m in INVENTED_DID.finditer(answer.body) if m.group(0).lower() not in evidence]
    assert not invented, f"an expansion that no message has: {invented} in {answer.body[:200]!r}"
