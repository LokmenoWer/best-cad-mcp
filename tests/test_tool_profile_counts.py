import hashlib
import re
from pathlib import Path

from src import server
from src.cad_understanding.plan import DANGEROUS_OPS, SAFE_PLAN_OPS


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PROFILE_COUNTS = {"agent": 63, "lean": 125, "core": 222, "full": 331}
# SHA-256 of sorted newline-separated names from four independent tools/list calls.
EXPECTED_MEMBERS = {
    "agent": "ecb6c3ba1288ad66a545348c99ac7d059347259b13a1f2a47887f0e274902b91",
    "lean": "0fd4992e5f22801a54a453e4aba41d4896fe14aed7e04c60d8c048ab9c14a028",
    "core": "3c465649e6790d8d18cfb75703471db39945fcfab7bc387bf540f75ed98a2d6b",
    "full": "68329fd41f4dd30ba491e9861bb2cd52674241f808744d6bd912e9325e7de73a",
}


def _readme_profile_counts(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    counts = {}
    for profile in EXPECTED_PROFILE_COUNTS:
        match = re.search(rf"\| `{profile}` \| (\d+) \|", text)
        assert match, f"{path.name} is missing the {profile} tool count"
        counts[profile] = int(match.group(1))
    return counts


def test_registered_tool_profiles_match_both_readmes():
    registered = {tool.name for tool in server._registered_tools()}
    names = registered | set(server._DISABLED_TOOL_NAMES)
    core_hidden = set(server._CORE_HIDDEN_TOOLS)
    lean_hidden = core_hidden | set(server._LEAN_EXTRA_HIDDEN_TOOLS)

    assert core_hidden <= names
    assert lean_hidden <= names
    assert server.AGENT_TOOLS <= names - core_hidden
    counts = {
        "agent": len(server.AGENT_TOOLS),
        "full": len(names),
        "core": len(names - core_hidden),
        "lean": len(names - lean_hidden),
    }

    assert counts == EXPECTED_PROFILE_COUNTS
    for profile, members in (("agent", server.AGENT_TOOLS), ("full", names),
                             ("core", names - core_hidden), ("lean", names - lean_hidden)):
        assert hashlib.sha256("\n".join(sorted(members)).encode()).hexdigest() == EXPECTED_MEMBERS[profile]
    assert "Registers 331 tools" in (ROOT / "src" / "server.py").read_text(encoding="utf-8")
    assert _readme_profile_counts(ROOT / "README.md") == EXPECTED_PROFILE_COUNTS
    assert _readme_profile_counts(ROOT / "README.zh-CN.md") == EXPECTED_PROFILE_COUNTS
    assert "send_command" in names
    assert "run_lisp" not in names
    assert "send_command" in DANGEROUS_OPS
    assert "send_command" not in SAFE_PLAN_OPS
    assert "run_lisp" not in SAFE_PLAN_OPS
    assert "run_lisp" not in DANGEROUS_OPS
