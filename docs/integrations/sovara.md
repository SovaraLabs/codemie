# Sovara integration

Sovara records CodeMie agent runs and workflow executions so you can inspect every
model and tool call, find failures, and turn what you learn into lessons: reusable
company policies, conventions and expertise. Agents read those lessons through the
Sovara MCP server.

Recording never slows CodeMie down. Runs are sent to Sovara in the background after
they finish; if Sovara is unavailable, runs complete normally and are not recorded.

## Configure CodeMie

Sovara support is included in CodeMie enterprise builds. For other installations,
use `poetry install --extras sovara`. Set these environment variables:

```bash
OBSERVABILITY_PROVIDER=sovara
SOVARA_SERVER_URL=https://app.sovara-labs.com
SOVARA_API_KEY=<organization-api-key>
```

Use `https://app.sovara-labs.com` for Sovara's hosted service, or your organization's
Sovara URL for an on-premises deployment. Supply an organization API key through
your deployment's secret configuration, then restart or redeploy CodeMie and its
workflow workers.

## Projects

Each CodeMie project records into the Sovara project whose key is the CodeMie project
name. Create the Sovara project before its runs are recorded, for example from the
same provisioning job that creates the CodeMie project. Runs in a CodeMie project
without a matching Sovara project are not recorded.

A conversation or workflow run is recorded in its project only when the user running
it is a member of that project, so other projects' members never see it. Conversations
with an assistant, and runs of a workflow, from a project you are not a member of,
such as a marketplace assistant, are not recorded.

## What is recorded

| CodeMie | Sovara |
| --- | --- |
| Conversation | A trace; each message is a turn |
| Workflow execution | A trace; each run or resume is a turn, and each agent node is a subtrace named after its assistant |
| Assistant called by another assistant | Steps of the calling assistant's turn, after the transfer call |
| Model call, tool call | A step with its input, output, token usage and errors |

To leave one request out, set `observability_traces_enabled` to `false` in the request
metadata.

## Use lessons in an assistant

1. Open the run in Sovara, then open **Lessons**, choose **New proposal for changes**,
   then **New lesson**. Try this sample company convention:

   | Field | Example |
   | --- | --- |
   | Title | Priority-one incident updates |
   | When to use | Drafting a status update for a priority-one incident. |
   | Content | At Northstar, a priority-one incident is called a Red Alert. Every update must include customer impact, the incident owner and the time of the next update. |

2. Choose **Save changes**, then **Apply to production**.
3. Add the Sovara MCP server (`https://platform.sovara-labs.com/mcp`, Streamable HTTP,
   OAuth) to the assistant, and tell it in its instructions to retrieve lessons for the
   project before answering. See [connection settings](https://docs.sovara-labs.com/mcp/configuration).
4. Ask the assistant: “Draft a priority-one incident update for checkout failures.
   Maya owns the incident; the next update is at 14:30.”
5. Check that the response uses **Red Alert** and includes the required fields. The
   recorded run shows the `retrieve` call and the lesson it returned.

See [creating and managing lessons](https://docs.sovara-labs.com/sovaradb/creating-managing-lessons).
