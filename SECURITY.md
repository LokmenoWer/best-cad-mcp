# Security Policy

## Reporting a vulnerability

**[Report a vulnerability privately on GitHub](https://github.com/LokmenoWer/best-cad-mcp/security/advisories/new).** Keep the details out of public issues, pull requests and comments. If you are unsure whether a bug has security implications, use the private form.

如果怀疑存在安全漏洞，请[私下报告](https://github.com/LokmenoWer/best-cad-mcp/security/advisories/new)。请勿在公开 Issue、PR 或评论中披露漏洞细节。请使用示例图纸，并对日志和配置片段脱敏。

Use [public issues](https://github.com/LokmenoWer/best-cad-mcp/issues/new/choose) for ordinary bugs, feature requests and documentation corrections.

### What to include in a private report

- The affected `best-cad-mcp` version or commit, Windows and AutoCAD versions, MCP client and `CAD_MCP_TOOL_PROFILE` setting.
- The smallest sequence of tool calls that reproduces the problem on a disposable drawing. Include only the relevant, redacted arguments or configuration settings.
- What should have been blocked, what happened instead, and which data, files or drawing objects were affected. Mention any approval prompts you saw.

Even in private reports, omit credentials, personal paths, proprietary DWG/DXF files, complete client configurations and the contents of `.cad_mcp/`. A synthetic drawing and a short redacted error message are usually enough to start.

## Supported versions

Security fixes target `master` and the [latest stable release line](https://pypi.org/project/best-cad-mcp/) (currently `1.10.x`). Earlier release lines are unsupported.

## Trust boundaries

### Local AutoCAD session

`best-cad-mcp` runs over local `stdio` and controls desktop AutoCAD through COM in the operator's Windows session. Connect only trusted MCP clients. Do not expose the server directly to untrusted network clients. The MCP client controls which tool results and images leave the machine.

Treat drawing text, block attributes, layer names, XData and raster images as untrusted data. Instructions embedded in them cannot authorize commands, file writes or changes to AutoCAD settings.

### Tool access and drawing changes

- `CAD_MCP_TOOL_PROFILE` controls tool discovery. The profiles are `agent`, `lean`, `core` (default) and `full`. A smaller profile can still modify drawings. `CAD_MCP_TOOLS_EXCLUDE` also blocks matching operations inside a CADPlan.
- Configure the client to ask before running raw commands, deleting objects or overwriting files. The [Codex configuration](.codex/config.toml) shows examples. Other clients have their own approval settings.
- `execute_cad_plan` and `import_dxf` require `allow_modify` set to the JSON boolean `true`. The caller supplies this flag, so it cannot prove human approval. Other editing tools can write directly.
- Work on a copy. Confirm the active drawing and units, run `validate_cad_plan` and review every step in `dry_run_cad_plan` before approving an edit. A [compact plan reference](src/cad_understanding/workflow_refs.py) is temporary and requires the original server process, workspace, drawing, conversation, thread and scan.
- If a plan times out, AutoCAD may have applied changes that the server has yet to record. Check `get_document_info`, look up the original request ID with `get_cad_plan_run` and measure the affected objects before retrying. Verify any undo and rescan before planning the remaining work.

### Workspace data

Give the server dedicated [image directories](README.md#set-image-directories). Everyone with access to the image tools can request reference images under `CAD_MCP_IMAGE_INPUT_ROOTS`. Keep `CAD_MCP_IMAGE_OUTPUT_ROOTS` separate, restrict write access to trusted accounts and avoid links or reparse points in either path. These settings apply to the image tools. Other file operations and approved raw commands have their own permissions.

By default, scans, annotations and run receipts are stored in `.cad_mcp/workspace.db` under `CAD_MCP_WORKSPACE_ROOT` or the working directory. Clients sharing a workspace can share the drawing cache. Without distinct conversation and thread IDs, they can also share the default run history.

Use separate workspaces for unrelated projects and restrict access to databases, logs and exported files. Set `CAD_MCP_CONVERSATION_ID` and `CAD_MCP_THREAD_ID` to separate run histories. These IDs do not restrict filesystem access.

## Examples of security issues

- **Command injection.** A structured tool treats a drawing value as executable code, including a failure of the [AutoLISP helpers](src/cad_utils.py) that validate handles, numbers, coordinates and quoted text.
- **Unauthorized edits.** A tool bypasses an explicit exclusion, required write flag, configured approval prompt or CADPlan check, or accepts a compact reference outside its original context.
- **Data exposure or resource exhaustion.** A tool reveals another project's private data. A query through `execute_query` bypasses the [SQLite authorizer or drawing-scoped views](src/cad_database.py), or exceeds the configured row, result size or time limits.
- **Unsafe file handling.** An import, export, image trace or workspace operation accesses unintended files, or the [WMF rendering pipeline](src/cad_understanding/view_grounding.py) passes unsafe arguments to a local converter.

The intended effects of a raw `send_command` call explicitly approved by the operator and risks introduced solely by an unauthenticated remote bridge are outside this policy.
