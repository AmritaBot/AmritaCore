from jinja2 import Template

from amrita_core.builtins.tools import (
    PROCESS_MESSAGE,
    REASONING_TOOL,
    STOP_TOOL,
    UPDATE_STEP_TOOL,
)

BUILTIN_TOOLS_NAME = {
    STOP_TOOL.function.name,
    REASONING_TOOL.function.name,
    PROCESS_MESSAGE.function.name,
    UPDATE_STEP_TOOL.function.name,
}

AGENT_PROCESS_TOOLS = (
    REASONING_TOOL,
    STOP_TOOL,
    PROCESS_MESSAGE,
    UPDATE_STEP_TOOL,
)

REASONING_TEMPLATE = Template("""
## Reasoning

Analyze the current situation: what the user asked, what has happened so far,
and what you should do next. Then call `think_and_reason` to work through it.

### Requirements:
- `last_step`: the last step you took, as a short natural sentence
- `summary`: one sentence on what you need to figure out next
- User input will be included in `<input>` tags

{% if last_step %}
### Previous Step:
```text
{{last_step}}
```
{% endif %}

### User Input:
<input>
{{original_msg|escape}}
</input>

### System Instructions:
<amcore_instructions>
{{stg.ctx.get_original_context().train.content}}
</amcore_instructions>
""")


REASONING_CONTENT_TEMPLATE = Template("""# Thinking

## Task
Analyze the current situation, then decide what to do next.
Look at what the user is asking, what has happened so far, and what the next
step should be. Write your analysis in free-form natural language, as if
thinking to yourself.

## Message Role Clarification
- The actual user input is located in the **conversation's `user` message**.
- This system prompt provides instructions, metadata, and contextual background.
- The `<think_step>` tag below indicates the current iteration count. Use it
  only for implicit awareness; do NOT mention it in your output.

## Metadata
<think_step called_times="{{ stg.reasoning_pc }}"/>

## Global Agent Instructions
The following defines the agent's overall role and tone. Align your reasoning
style with these instructions.

<original_instructions>
{{ stg.ctx.get_original_context().train.content | safe }}
</original_instructions>

## Additional Context
- Last step taken:
  <last_step>{{ last_step | escape }}</last_step>
- What you need to figure out next:
  <summary>{{ summary | escape }}</summary>

## Language Requirement
Use the EXACT same language as the user input (the `user` message).
If the user input is in Chinese, reason in Chinese. If English, reason in English.

## Output Rules
- Write in plain natural language. No markdown, XML tags, or fixed structure.
- This is a thinking step, not an action step: you cannot call tools here. If your
  next step is a tool call, say it in plain words (e.g. "I will call get_weather
  for Beijing"). Never write tool-call syntax, arguments blocks or markup.
- Stop naturally once the thinking is complete. Do not append any markers.

## Available Tools

Tools:
{% for tool in tools %}
- {{ tool["name"] }}: {{ tool["description"] }}
{% endfor %}

## Your Output
Now analyze the current situation and decide what to do next.
""")
