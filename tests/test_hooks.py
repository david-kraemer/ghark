"""Checks for the Claude Code hooks."""

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

import ghark.hooks
import ghark.models
import ghark.wake

SIGNED = "Done.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
QUOTED_UNSIGNED = (
    "> 🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\nFixed."
)
QUOTED_SIGNED = f"{QUOTED_UNSIGNED}\n\n{SIGNED}"
HEREDOC = """gh pr comment 12 --body "$(cat <<'EOF'
Fixed the off-by-one. It's in `parse()`.
{tail}
EOF
)\""""


def decision(command: str, cwd: str = ".", tool_name: str = "Bash") -> str:
    """Run the hook in process and return "deny" or "allow"."""
    payload = {
        "session_id": "s",
        "cwd": cwd,
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"command": command, "description": "test"},
    }
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
    stdout = io.StringIO()
    with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(stdout):
        ghark.hooks.signature_hook()
    if not stdout.getvalue():
        return "allow"
    output = json.loads(stdout.getvalue())["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    return output["permissionDecision"]


class SignatureHookCliTests(unittest.TestCase):
    def test_pr_comment_body_flags(self) -> None:
        for flag in ("--body", "-b"):
            with self.subTest(flag=flag):
                self.assertEqual(decision(f"gh pr comment 12 {flag} 'Fixed.'"), "deny")
                self.assertEqual(
                    decision(f"gh pr comment 12 {flag} '{SIGNED}'"), "allow"
                )
        self.assertEqual(decision('gh pr comment 12 --body="Fixed."'), "deny")
        self.assertEqual(decision("gh pr comment 12 -bFixed."), "deny")

    def test_heredoc_body(self) -> None:
        self.assertEqual(decision(HEREDOC.format(tail="Thanks.")), "deny")
        self.assertEqual(decision(HEREDOC.format(tail=SIGNED)), "allow")

    def test_review_and_issue_comment(self) -> None:
        self.assertEqual(decision("gh pr review 3 --comment -b 'Looks off'"), "deny")
        self.assertEqual(
            decision("gh pr review 3 --request-changes --body 'no'"), "deny"
        )
        self.assertEqual(decision("gh pr review 3 --approve"), "allow")
        self.assertEqual(decision("gh issue comment 9 --body 'ok'"), "deny")
        self.assertEqual(decision(f"gh issue comment 9 --body '{SIGNED}'"), "allow")

    def test_global_repo_flags_before_subcommand(self) -> None:
        for prefix in (
            "gh -R owner/repo",
            "gh --repo owner/repo",
            "gh --repo=owner/repo",
            "gh -Rowner/repo",
            "gh --hostname ghe.example.com",
            "gh --hostname=ghe.example.com",
            "gh --hostname ghe.example.com -R owner/repo",
        ):
            for subcommand in (
                "pr comment 12",
                "pr review 12 --comment",
                "issue comment 9",
            ):
                with self.subTest(prefix=prefix, subcommand=subcommand):
                    self.assertEqual(decision(f"{prefix} {subcommand} -b 'hi'"), "deny")
                    self.assertEqual(
                        decision(f"{prefix} {subcommand} -b '{SIGNED}'"), "allow"
                    )

    def test_global_hostname_flags_with_double_quoted_body(self) -> None:
        self.assertEqual(
            decision('gh --hostname ghe.example.com pr comment 1 --body "hello"'),
            "deny",
        )
        self.assertEqual(
            decision(f'gh --hostname ghe.example.com pr comment 1 --body "{SIGNED}"'),
            "allow",
        )
        self.assertEqual(
            decision('gh --hostname=ghe.example.com pr review 1 --comment -b "hello"'),
            "deny",
        )
        self.assertEqual(
            decision(
                f'gh --hostname=ghe.example.com pr review 1 --comment -b "{SIGNED}"'
            ),
            "allow",
        )

    def test_compound_command_checks_each_gh_call(self) -> None:
        command = f"cd repo && git push && gh pr comment 1 -b '{SIGNED}'\n"
        self.assertEqual(decision(command), "allow")
        self.assertEqual(decision(command + "gh pr comment 1 -b 'again'"), "deny")
        self.assertEqual(decision("git push; /usr/bin/gh pr comment 1 -b x"), "deny")
        self.assertEqual(
            decision("GH_HOST=github.com gh pr comment 1 -b x"),
            "deny",
        )
        self.assertEqual(
            decision("FOO=1 GH_HOST=github.com gh pr comment 1 -b x"),
            "deny",
        )
        self.assertEqual(decision("(gh pr comment 1 -b x)"), "deny")
        self.assertEqual(decision('echo "run:" gh pr comment 1 -b x'), "allow")

    def test_body_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "plain.md").write_text("Fixed.\n")
            pathlib.Path(tmp, "signed.md").write_text(SIGNED)
            for flag in ("--body-file ", "-F ", "--body-file="):
                with self.subTest(flag=flag):
                    plain = f"gh pr comment 1 {flag}plain.md"
                    signed = f"gh pr comment 1 {flag}signed.md"
                    self.assertEqual(decision(plain, tmp), "deny")
                    self.assertEqual(decision(signed, tmp), "allow")
            absolute = pathlib.Path(tmp) / "plain.md"
            self.assertEqual(decision(f"gh pr review 1 -c -F {absolute}"), "deny")
        self.assertIsNone(
            ghark.hooks.unsigned_comment(
                "gh pr comment 1 -F ~nonexistentuser12345/body.md", "/tmp"
            )
        )

    def test_denial_names_the_signature(self) -> None:
        reason = ghark.hooks._denial_reason("--body")
        self.assertIn(
            "🤖 Generated with [Claude Code](https://claude.com/claude-code)", reason
        )
        self.assertIn(ghark.models.AGENT_MARKER, reason)

    def test_quoted_signature_without_trailing_signature_is_denied(self) -> None:
        self.assertEqual(
            decision(f"gh pr comment 12 --body '{QUOTED_UNSIGNED}'"), "deny"
        )
        self.assertEqual(
            decision(f"gh pr comment 12 --body '{QUOTED_SIGNED}'"), "allow"
        )
        self.assertEqual(decision(HEREDOC.format(tail=QUOTED_UNSIGNED)), "deny")
        self.assertEqual(decision(HEREDOC.format(tail=QUOTED_SIGNED)), "allow")
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "quoted.md").write_text(QUOTED_UNSIGNED)
            pathlib.Path(tmp, "quoted_signed.md").write_text(QUOTED_SIGNED)
            self.assertEqual(decision("gh pr comment 1 -F quoted.md", tmp), "deny")
            self.assertEqual(
                decision("gh pr comment 1 -F quoted_signed.md", tmp), "allow"
            )
            pathlib.Path(tmp, "quoted.json").write_text(
                json.dumps({"body": QUOTED_UNSIGNED})
            )
            pathlib.Path(tmp, "quoted_signed.json").write_text(
                json.dumps({"body": QUOTED_SIGNED})
            )
            self.assertEqual(
                decision("gh api repos/o/r/pulls/1/reviews --input quoted.json", tmp),
                "deny",
            )
            self.assertEqual(
                decision(
                    "gh api repos/o/r/pulls/1/reviews --input quoted_signed.json", tmp
                ),
                "allow",
            )

    def test_agent_marker_accepted_across_cli_heredoc_file_and_api(self) -> None:
        marker = ghark.models.AGENT_MARKER
        signed_standalone = f"Done.\n\n{marker}"
        signed_inline = f"Done. {marker}"
        signed_upper = "Done.\n\n<!-- GHARK:AGENT -->"
        quoted_unsigned = f"> {marker}\n\nFixed."
        quoted_signed = f"{quoted_unsigned}\n\n{marker}"

        for body in (signed_standalone, signed_inline, signed_upper, quoted_signed):
            with self.subTest(body=body):
                self.assertEqual(decision(f"gh pr comment 12 --body '{body}'"), "allow")
        self.assertEqual(
            decision(f"gh pr comment 12 --body '{quoted_unsigned}'"), "deny"
        )
        self.assertEqual(decision(HEREDOC.format(tail=signed_standalone)), "allow")
        self.assertEqual(decision(HEREDOC.format(tail=quoted_unsigned)), "deny")

        stdin_heredoc = f"gh pr comment 12 -F - <<'EOF'\n{signed_standalone}\nEOF\n"
        self.assertEqual(decision(stdin_heredoc), "allow")
        stdin_quoted = f"gh pr comment 12 -F - <<'EOF'\n{quoted_unsigned}\nEOF\n"
        self.assertEqual(decision(stdin_quoted), "deny")

        self.assertEqual(
            decision(
                f"gh api repos/o/r/issues/12/comments -f body='{signed_standalone}'"
            ),
            "allow",
        )
        gql_var = (
            "gh api graphql -f query='mutation($b: String!) { "
            'addComment(input: {subjectId: "x", body: $b}) '
            "{ clientMutationId } }' "
            f"-f b='{signed_standalone}'"
        )
        self.assertEqual(decision(gql_var), "allow")
        gql_inline = (
            "gh api graphql -f query='mutation { addComment(input: "
            f'{{subjectId: "x", body: "Done. {marker}"}}) '
            "{ clientMutationId } }'"
        )
        self.assertEqual(decision(gql_inline), "allow")

        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "marker.md").write_text(signed_standalone)
            pathlib.Path(tmp, "quoted_marker.md").write_text(quoted_unsigned)
            pathlib.Path(tmp, "marker.json").write_text(
                json.dumps({"body": signed_standalone})
            )
            self.assertEqual(decision("gh pr comment 1 -F marker.md", tmp), "allow")
            self.assertEqual(
                decision("gh pr comment 1 -F quoted_marker.md", tmp), "deny"
            )
            self.assertEqual(
                decision("gh api repos/o/r/pulls/1/reviews --input marker.json", tmp),
                "allow",
            )


class SignatureHookApiTests(unittest.TestCase):
    def test_rest_comment_endpoints(self) -> None:
        for endpoint in (
            "repos/o/r/issues/12/comments",
            "/repos/o/r/pulls/12/comments",
            "repos/o/r/pulls/12/comments/99/replies",
            "repos/o/r/pulls/12/reviews",
            "repos/o/r/pulls/12/reviews/7/events",
        ):
            for flag in ("-f", "-F", "--field", "--raw-field"):
                with self.subTest(endpoint=endpoint, flag=flag):
                    command = f"gh api {endpoint} {flag} body='Fixed.'"
                    self.assertEqual(decision(command), "deny")
                    command = f"gh api {endpoint} {flag} body='{SIGNED}'"
                    self.assertEqual(decision(command), "allow")
        self.assertEqual(
            decision("gh api -X POST repos/o/r/issues/1/comments -fbody=x"), "deny"
        )
        self.assertEqual(
            decision("gh api --method=POST repos/o/r/issues/1/comments -f body=x"),
            "deny",
        )

    def test_review_inline_comment_bodies(self) -> None:
        command = (
            "gh api repos/o/r/pulls/1/reviews -f event=COMMENT "
            f"-f body='{SIGNED}' -f 'comments[][body]=nit'"
        )
        self.assertEqual(decision(command), "deny")
        command = "gh api repos/o/r/pulls/1/reviews -f event=APPROVE"
        self.assertEqual(decision(command), "allow")

    def test_reads_are_allowed(self) -> None:
        self.assertEqual(decision("gh api repos/o/r/issues/1/comments"), "allow")
        self.assertEqual(
            decision("gh api repos/o/r/pulls/1/comments --jq '.[].body'"), "allow"
        )
        self.assertEqual(
            decision("gh api -X PATCH repos/o/r/issues/comments/5 -f body=x"),
            "allow",
        )
        self.assertEqual(decision("gh api repos/o/r/labels -f name=bug"), "allow")

    def test_input_and_field_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "plain.json").write_text(json.dumps({"body": "Fixed."}))
            pathlib.Path(tmp, "signed.json").write_text(json.dumps({"body": SIGNED}))
            pathlib.Path(tmp, "approve.json").write_text('{"event": "APPROVE"}')
            pathlib.Path(tmp, "plain.md").write_text("Fixed.")
            endpoint = "repos/o/r/pulls/1/reviews"
            for name, expected in (
                ("plain.json", "deny"),
                ("signed.json", "allow"),
                ("approve.json", "allow"),
                ("missing.json", "allow"),
            ):
                with self.subTest(name=name):
                    command = f"gh api {endpoint} --input {name}"
                    self.assertEqual(decision(command, tmp), expected)
            command = "gh api repos/o/r/issues/1/comments -F body=@plain.md"
            self.assertEqual(decision(command, tmp), "deny")

    def test_graphql_comment_mutation(self) -> None:
        query = (
            "mutation($id: ID!, $body: String!) { "
            "addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }"
        )
        command = f"gh api graphql -f query='{query}' -f id=X -f body='Fixed.'"
        self.assertEqual(decision(command), "deny")
        command = f"gh api graphql -f query='{query}' -f id=X -f body='{SIGNED}'"
        self.assertEqual(decision(command), "allow")
        command = (
            f"gh api graphql -f query='{query}' -f id=X -f body='{QUOTED_UNSIGNED}'"
        )
        self.assertEqual(decision(command), "deny")
        command = f"gh api graphql -f query='{query}' -f id=X -f body='{QUOTED_SIGNED}'"
        self.assertEqual(decision(command), "allow")
        inline_signed = (
            "mutation {\n"
            '  addComment(input: {subjectId: "X", body: "Done.\\n\\n'
            '🤖 Generated with [Claude Code]"}) {\n'
            "    clientMutationId\n"
            "  }\n"
            "}"
        )
        self.assertEqual(
            decision(f"gh api graphql -f query='{inline_signed}'"), "allow"
        )
        inline_unsigned = (
            'mutation { addComment(input: {subjectId: "X", body: "Fixed."})'
            " { clientMutationId } }"
        )
        self.assertEqual(
            decision(f"gh api graphql -f query='{inline_unsigned}'"), "deny"
        )
        command = "gh api graphql -f query='{ viewer { login } }'"
        self.assertEqual(decision(command), "allow")

    def test_graphql_raw_field_at_mention_and_endpoint_variants(self) -> None:
        query = (
            "mutation($id: ID!, $body: String!) { "
            "addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }"
        )
        self.assertEqual(
            decision(
                f"gh api graphql -f query='{query}' -f id=X "
                "-f body='@alice please review'"
            ),
            "deny",
        )
        self.assertEqual(
            decision(
                f"gh api graphql -f query='{query}' -f id=X "
                f"-f body='@alice please review\n\n{SIGNED}'"
            ),
            "allow",
        )
        self.assertEqual(
            decision(f"gh api graphql -f query='{query}' -f id=X -F body=@file.md"),
            "allow",
        )
        for endpoint in ("/graphql", "https://api.github.com/graphql"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    decision(
                        f"gh api {endpoint} -f query='{query}' -f id=X -f body='Fixed.'"
                    ),
                    "deny",
                )
                self.assertEqual(
                    decision(
                        f"gh api {endpoint} -f query='{query}' "
                        f"-f id=X -f body='{SIGNED}'"
                    ),
                    "allow",
                )
        self.assertEqual(
            decision(f"gh api graphql -f 'query={query}' -f id=X -f body='Fixed.'"),
            "deny",
        )

    def test_rest_empty_flag_value_and_single_quoted_field(self) -> None:
        self.assertEqual(
            decision("gh api repos/o/r/issues/1/comments --jq=\"\" -f body='Fixed.'"),
            "deny",
        )
        self.assertEqual(
            decision("gh api repos/o/r/issues/1/comments --jq \"\" -f body='Fixed.'"),
            "deny",
        )
        self.assertEqual(
            decision("gh api repos/o/r/issues/1/comments -f 'body=costs $5'"),
            "deny",
        )


class SignatureHookFailOpenTests(unittest.TestCase):
    def test_unknown_bodies_are_allowed(self) -> None:
        for command in (
            'gh pr comment 1 --body "$BODY"',
            'gh pr comment 1 --body "$(cat notes.md)"',
            "gh pr comment 1 --body `cat notes.md`",
            "cat notes.md | gh pr comment 1 -F -",
            "gh pr comment 1 --body 'unbalanced",
            "printf x > /tmp/c.md && gh pr comment 1 -F /tmp/c.md",
        ):
            with self.subTest(command=command):
                self.assertEqual(decision(command), "allow")

    def test_quoted_heredoc_on_stdin(self) -> None:
        command = "gh pr comment 1 -F - <<'EOF'\nFixed\nEOF"
        self.assertEqual(decision(command), "deny")
        command = f"gh pr comment 1 -F - <<'EOF'\n{SIGNED}\nEOF"
        self.assertEqual(decision(command), "allow")
        command = f"gh pr comment 1 -F - <<'EOF'\n{QUOTED_UNSIGNED}\nEOF"
        self.assertEqual(decision(command), "deny")
        command = f"gh pr comment 1 -F - <<'EOF'\n{QUOTED_SIGNED}\nEOF"
        self.assertEqual(decision(command), "allow")
        # Incomplete heredoc without closing tag fails open.
        self.assertEqual(decision("gh pr comment 1 -F - <<'EOF'\nFixed"), "allow")
        # JSON stdin heredoc checks parsed body values.
        json_unsigned = json.dumps({"body": QUOTED_UNSIGNED}, indent=2)
        json_signed = json.dumps({"body": QUOTED_SIGNED}, indent=2)
        endpoint = "repos/o/r/pulls/1/reviews"
        self.assertEqual(
            decision(f"gh api {endpoint} --input - <<'EOF'\n{json_unsigned}\nEOF"),
            "deny",
        )
        self.assertEqual(
            decision(f"gh api {endpoint} --input - <<'EOF'\n{json_signed}\nEOF"),
            "allow",
        )

    def test_stdin_heredoc_edge_cases(self) -> None:
        # Apostrophes inside a quoted stdin heredoc must not break lexing.
        self.assertEqual(
            decision("gh pr comment 1 -F - <<'EOF'\nIt's fixed.\nEOF"),
            "deny",
        )
        self.assertEqual(
            decision(f"gh pr comment 1 -F - <<'EOF'\nIt's fixed.\n\n{SIGNED}\nEOF"),
            "allow",
        )
        # Mentioning a gh command inside a signed heredoc body is not an invocation.
        self.assertEqual(
            decision(
                "gh pr comment 1 -F - <<'EOF'\n"
                "Run: gh pr comment 1 -b 'hello'\n\n"
                f"{SIGNED}\nEOF"
            ),
            "allow",
        )
        # Earlier unrelated heredocs must not leak into later gh invocations.
        self.assertEqual(
            decision(
                "cat <<'NOTE'\ndraft\nNOTE\n"
                f"gh pr comment 1 -F - <<'EOF'\n{SIGNED}\nEOF"
            ),
            "allow",
        )
        self.assertEqual(
            decision(
                "cat <<'NOTE'\ndraft\nNOTE\ngh pr comment 1 -F - <<'EOF'\nunsigned\nEOF"
            ),
            "deny",
        )
        self.assertEqual(
            decision("cat <<'NOTE'\ndraft\nNOTE\ncat signed.md | gh pr comment 1 -F -"),
            "allow",
        )
        # Indented EOF does not close <<'EOF' early; tab-indented EOF closes <<-'EOF'.
        self.assertEqual(
            decision(f"gh pr comment 1 -F - <<'EOF'\n  EOF\n{SIGNED}\nEOF"),
            "allow",
        )
        self.assertEqual(
            decision("gh pr comment 1 -F - <<-'EOF'\n\tFixed.\n\tEOF"),
            "deny",
        )
        self.assertEqual(
            decision(f"gh pr comment 1 -F - <<-'EOF'\n\t{SIGNED}\n\tEOF"),
            "allow",
        )
        # Space-indented EOF does not close <<-'EOF'.
        self.assertEqual(
            decision(f"gh pr comment 1 -F - <<-'EOF'\n  EOF\n\t{SIGNED}\n\tEOF"),
            "allow",
        )
        # CRLF line endings work for stdin heredocs.
        self.assertEqual(
            decision("gh pr comment 1 -F - <<'EOF'\r\nIt's fixed.\r\nEOF\r\n"),
            "deny",
        )
        self.assertEqual(
            decision(f"gh pr comment 1 -F - <<'EOF'\r\n{SIGNED}\r\nEOF\r\n"),
            "allow",
        )
        # Unquoted heredoc fails open without breaking later commands.
        self.assertEqual(
            decision("gh pr comment 1 -F - <<EOF\nIt's fixed.\nEOF"),
            "allow",
        )
        self.assertEqual(
            decision(
                "gh pr comment 1 -F - <<EOF\nIt's fixed.\nEOF\n"
                "gh pr comment 2 -b 'unsigned'"
            ),
            "deny",
        )
        # Redirections alongside stdin heredoc do not break binding.
        self.assertEqual(
            decision("gh pr comment 1 -F - <<'EOF' 2>/dev/null\nFixed.\nEOF"),
            "deny",
        )

    def test_single_quoted_dollar_is_literal(self) -> None:
        self.assertEqual(decision("gh pr comment 1 --body 'costs $5'"), "deny")
        self.assertEqual(decision("gh pr comment 1 --body '$BODY'"), "deny")
        self.assertEqual(
            decision(f"gh pr comment 1 --body '$BODY\n\n{SIGNED}'"), "allow"
        )

    def test_quote_aware_literal_text_not_tricked_by_other_single_quotes(self) -> None:
        # Single-quoted '$BODY' elsewhere in the command must not make a
        # double-quoted "$BODY" look single-quoted.
        for command in (
            "gh pr comment 1 --body \"$BODY\" --repo 'x' # '$BODY'",
            "gh pr comment 1 --body \"$BODY\" --title '$BODY'",
            "gh api repos/o/r/issues/1/comments -f body=\"$BODY\" -f extra='$BODY'",
            'gh pr comment 1 --body "\\\\$BODY"',
            'gh pr comment 1 --body "$(cat <<EOF\nhello $USER\nEOF\n)"',
        ):
            with self.subTest(command=command):
                self.assertIsNone(ghark.hooks.unsigned_comment(command, "."))
                self.assertEqual(decision(command), "allow")

        # Escaped dollar signs and literal unquoted heredocs remain literal.
        for command in (
            'gh pr comment 1 --body "costs \\$5"',
            "gh pr comment 1 --body costs\\ \\$5",
            'gh pr comment 1 --body "$(cat <<EOF\nhello world\nEOF\n)"',
            "gh pr comment 1 --body 'costs $5' # \"$5\"",
        ):
            with self.subTest(command=command):
                self.assertEqual(decision(command), "deny")

    def test_shell_comments_and_midword_hashes(self) -> None:
        self.assertIsNone(
            ghark.hooks.unsigned_comment(
                f"gh pr comment 1 --body '{SIGNED}' # --body 'unsigned'", "."
            )
        )
        self.assertIsNone(
            ghark.hooks.unsigned_comment(
                "echo ok # && gh pr comment 1 --body 'unsigned'", "."
            )
        )
        self.assertEqual(
            ghark.hooks.unsigned_comment(
                'gh pr comment 1 --body "hello" # don\'t forget', "."
            ),
            "--body",
        )
        self.assertEqual(
            ghark.hooks.unsigned_comment(
                "echo ok # <<EOF\ngh pr comment 1 -b 'unsigned'", "."
            ),
            "--body",
        )
        self.assertEqual(
            ghark.hooks.unsigned_comment("gh pr comment 1 --body foo#bar", "."),
            "--body",
        )

    def test_cmd_subst_nested_quotes_heredocs_ansi_c_and_pid_var(self) -> None:
        signed_quoted_heredoc = (
            "gh pr comment 1 --body \"$(cat <<'EOF'\n"
            'Fixed "the --body bug"\n\n'
            f'{SIGNED}\nEOF\n)"'
        )
        unsigned_quoted_heredoc = (
            'gh pr comment 1 --body "$(cat <<\'EOF\'\nFixed "the bug"\nEOF\n)"'
        )
        double_quoted_tag_heredoc = (
            'gh pr comment 1 --body "$(cat <<"EOF"\nhello $USER\nEOF\n)"'
        )
        two_heredocs = (
            "gh pr comment 1 --body \"$(cat <<'EOF'\n"
            f'{SIGNED}\nEOF\n)" && '
            "gh pr comment 2 --body \"$(cat <<'EOF'\n"
            'Fixed "bug 2"\nEOF\n)"'
        )
        self.assertIsNone(ghark.hooks.unsigned_comment(signed_quoted_heredoc, "."))
        self.assertEqual(
            ghark.hooks.unsigned_comment(unsigned_quoted_heredoc, "."), "--body"
        )
        self.assertEqual(
            ghark.hooks.unsigned_comment(double_quoted_tag_heredoc, "."), "--body"
        )
        self.assertEqual(ghark.hooks.unsigned_comment(two_heredocs, "."), "--body")
        self.assertIsNone(
            ghark.hooks.unsigned_comment(
                'gh pr comment 1 --body "$(echo "foo -b bar")"', "."
            )
        )
        self.assertIsNone(
            ghark.hooks.unsigned_comment(
                "echo $'it\\'s ok' && gh pr comment 1 -b 'unsigned'", "."
            )
        )
        self.assertIsNone(
            ghark.hooks.unsigned_comment('gh pr comment 1 --body "$$"', ".")
        )

    def test_empty_and_whitespace_bodies_are_allowed(self) -> None:
        for command in (
            'gh pr review 3 --approve --body ""',
            'gh pr review 3 --approve -b "   "',
            'gh api repos/o/r/pulls/1/reviews -f event=APPROVE -f body=""',
            "gh api graphql -f query='mutation($b: String!) { "
            'addPullRequestReview(input: {pullRequestId: "x", body: $b}) '
            "{ clientMutationId } }' -f b=''",
        ):
            with self.subTest(command=command):
                self.assertEqual(decision(command), "allow")
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "empty_approve.json").write_text(
                json.dumps({"event": "APPROVE", "body": ""})
            )
            pathlib.Path(tmp, "blank.md").write_text("  \n\t ")
            self.assertEqual(
                decision(
                    "gh api repos/o/r/pulls/1/reviews --input empty_approve.json", tmp
                ),
                "allow",
            )
            self.assertEqual(
                decision("gh pr review 3 --approve --body-file blank.md", tmp),
                "allow",
            )

    def test_unrelated_input_is_allowed(self) -> None:
        self.assertEqual(decision("git commit -m 'gh pr comment -b x'"), "allow")
        self.assertEqual(decision("gh pr view 1 --comments"), "allow")
        self.assertEqual(decision("gh pr comment 1 -b x", tool_name="Edit"), "allow")
        stdin = io.TextIOWrapper(io.BytesIO(b"not json"))
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(stdout):
            ghark.hooks.signature_hook()
        self.assertEqual(stdout.getvalue(), "")

    def test_non_string_cwd_does_not_crash(self) -> None:
        payload = {
            "cwd": 123,
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr comment 1 -b 'Fixed.'"},
        }
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(stdout):
            ghark.hooks.signature_hook()
        output = json.loads(stdout.getvalue())["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")


class SignatureHookEntryPointTests(unittest.TestCase):
    def test_console_script_denies(self) -> None:
        payload = {
            "cwd": ".",
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr comment 1 -b x"},
        }
        script = pathlib.Path(sys.executable).with_name("ghark-hook-signature")
        if not script.exists():
            self.skipTest("console script not installed")
        result = subprocess.run(
            [str(script)],
            input=json.dumps(payload).encode(),
            capture_output=True,
            check=True,
            timeout=30,
        )
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")


PR_URL = "https://github.com/owner/repo/pull/12"


class SubscribeContextTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_env = {
            k: v for k, v in os.environ.items() if k not in {"GHARK_HOST", "GH_HOST"}
        }
        self.enterContext(mock.patch.dict(os.environ, clean_env, clear=True))

    def test_repo_flag_and_new_alias_count_as_create(self) -> None:
        for command in (
            "gh -R owner/repo pr create --fill",
            "gh -Rowner/repo pr create --fill",
            "gh --repo=owner/repo pr create --fill",
            "gh --hostname  ghe.example.com pr create",
            "gh --hostname=ghe.example.com -R owner/repo pr create --fill",
            "gh pr new --fill",
        ):
            with self.subTest(command=command):
                context = ghark.hooks.subscribe_context(_event(command=command))
                self.assertIsNotNone(context)

    def test_successful_create_names_url_and_tool(self) -> None:
        context = ghark.hooks.subscribe_context(_event())

        assert context is not None
        self.assertIn(f'"{PR_URL}"', context)
        self.assertIn("mcp__ghark__subscribe", context)
        self.assertNotIn("Monitor", context)

    def test_uses_last_url_on_stdout(self) -> None:
        stdout = f"See https://github.com/owner/repo/pull/3 for context\n{PR_URL}\n"
        context = ghark.hooks.subscribe_context(_event(stdout=stdout))

        assert context is not None
        self.assertIn(f'"{PR_URL}"', context)
        self.assertNotIn("/pull/3", context)

    def test_create_in_compound_command(self) -> None:
        command = 'git push -u origin HEAD && gh pr create --fill --title "x"'
        context = ghark.hooks.subscribe_context(_event(command=command))

        assert context is not None
        self.assertIn(PR_URL, context)

    def test_missing_url_gives_generic_reminder(self) -> None:
        context = ghark.hooks.subscribe_context(_event(stdout=""))

        assert context is not None
        self.assertIn("mcp__ghark__subscribe", context)
        self.assertNotIn("github.com", context)

    def test_ignores_other_commands(self) -> None:
        for command in ("gh pr view 12", "gh pr list", "git status", "gh issue create"):
            with self.subTest(command=command):
                self.assertIsNone(
                    ghark.hooks.subscribe_context(_event(command=command))
                )

    def test_ignores_other_tools(self) -> None:
        event = _event() | {"tool_name": "Read"}

        self.assertIsNone(ghark.hooks.subscribe_context(event))

    def test_ignores_interrupted_run(self) -> None:
        event = _event(interrupted=True)

        self.assertIsNone(ghark.hooks.subscribe_context(event))

    def test_ignores_malformed_fields(self) -> None:
        for event in (
            {},
            {"tool_name": "Bash", "tool_input": "gh pr create"},
            {"tool_name": "Bash", "tool_input": {"command": "gh pr create"}},
            _event() | {"tool_response": "https://github.com/o/r/pull/1"},
        ):
            with self.subTest(event=event):
                self.assertIsNone(ghark.hooks.subscribe_context(event))

    def test_ignores_quoted_or_commented_gh_pr_create_strings(self) -> None:
        for command in (
            'echo "gh pr create"',
            "printf '%s\\n' 'gh pr new'",
            "git commit -m 'mention gh pr create in message'",
            "# gh pr create",
        ):
            with self.subTest(command=command):
                self.assertIsNone(
                    ghark.hooks.subscribe_context(_event(command=command))
                )

    def test_enterprise_host_extracts_matching_url_and_fails_open(self) -> None:
        ghe_url = "https://ghe.example.com/owner/repo/pull/42"
        upper_url = "https://GHE.EXAMPLE.COM/owner/repo/pull/42"
        spoofed = "https://evil-ghe.example.com/owner/repo/pull/99\n"

        ctx = ghark.hooks.subscribe_context(
            _event(stdout=f"{PR_URL}\n{ghe_url}\n"), host="ghe.example.com"
        )
        assert ctx is not None
        self.assertIn(f'"{ghe_url}"', ctx)
        self.assertNotIn(PR_URL, ctx)

        ctx_upper = ghark.hooks.subscribe_context(
            _event(stdout=f"{upper_url}\n"), host="ghe.example.com"
        )
        assert ctx_upper is not None
        self.assertIn(f'"{upper_url}"', ctx_upper)

        ctx_spoofed = ghark.hooks.subscribe_context(
            _event(stdout=spoofed), host="ghe.example.com"
        )
        assert ctx_spoofed is not None
        self.assertNotIn("evil-ghe.example.com", ctx_spoofed)

        with mock.patch.dict(
            os.environ,
            {"GHARK_HOST": "ghe.example.com", "GH_HOST": "other.example.com"},
            clear=True,
        ):
            ctx_env = ghark.hooks.subscribe_context(_event(stdout=f"{ghe_url}\n"))
            assert ctx_env is not None
            self.assertIn(f'"{ghe_url}"', ctx_env)

        with mock.patch.dict(os.environ, {"GH_HOST": "ghe.example.com"}, clear=True):
            ctx_gh_host = ghark.hooks.subscribe_context(_event(stdout=f"{ghe_url}\n"))
            assert ctx_gh_host is not None
            self.assertIn(f'"{ghe_url}"', ctx_gh_host)

        with mock.patch.dict(
            os.environ, {"GHARK_HOST": "https://invalid host"}, clear=True
        ):
            ctx_fail_open = ghark.hooks.subscribe_context(_event(stdout=f"{PR_URL}\n"))
            assert ctx_fail_open is not None
            self.assertIn(f'"{PR_URL}"', ctx_fail_open)

        http_url = "http://ghe.example.com/owner/repo/pull/42"
        ctx_http = ghark.hooks.subscribe_context(
            _event(stdout=f"Opened ({http_url}).\n"), host="ghe.example.com"
        )
        assert ctx_http is not None
        self.assertIn(f'"{http_url}"', ctx_http)

        for rejected in (
            f"https://evil.com/{ghe_url}\n",
            "https://ghe.example.com/owner/repo/pull/0\n",
            "https://ghe.example.com/owner/repo/pull/42abc\n",
            "https://ghe.example.com/owner/repo/pull/٠١٢\n",
        ):
            with self.subTest(rejected=rejected):
                ctx_rejected = ghark.hooks.subscribe_context(
                    _event(stdout=rejected), host="ghe.example.com"
                )
                assert ctx_rejected is not None
                self.assertNotIn("ghe.example.com", ctx_rejected)


class SubscribeHookTests(unittest.TestCase):
    def test_prints_post_tool_use_context(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            output = _run_main(json.dumps(_event()))

        payload = json.loads(output)
        specific = payload["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PostToolUse")
        self.assertIn(PR_URL, specific["additionalContext"])

    def test_prints_enterprise_host_context_from_env(self) -> None:
        ghe_url = "https://ghe.example.com/owner/repo/pull/77"
        with mock.patch.dict(os.environ, {"GHARK_HOST": "ghe.example.com"}, clear=True):
            output = _run_main(json.dumps(_event(stdout=f"{ghe_url}\n")))

        payload = json.loads(output)
        specific = payload["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PostToolUse")
        self.assertIn(ghe_url, specific["additionalContext"])

    def test_prints_nothing_for_other_commands(self) -> None:
        self.assertEqual(_run_main(json.dumps(_event(command="ls"))), "")

    def test_prints_nothing_for_invalid_json(self) -> None:
        self.assertEqual(_run_main("not json"), "")
        self.assertEqual(_run_main("[]"), "")


class WakeDecisionTests(unittest.TestCase):
    def test_flagged_requests_name_their_prs(self) -> None:
        flag = ghark.wake.WakeFlag(
            lease_pid=200, triggers=(("review", ("owner/repo#12",)),)
        )
        message = ghark.wake.wake_message(flag, overdue=False)

        assert message is not None
        self.assertIn("owner/repo#12", message)
        self.assertIn("pending_events", message)

    def test_flagged_outcomes_and_combined_activity_messages(self) -> None:
        merged = ghark.wake.wake_message(
            ghark.wake.WakeFlag(triggers=(("merged", ("owner/repo#12",)),)),
            overdue=False,
        )
        assert merged is not None
        self.assertIn("Merged PRs: owner/repo#12.", merged)
        self.assertIn("Call pending_events and report the PR outcomes.", merged)
        self.assertNotIn("review requests", merged)

        closed = ghark.wake.wake_message(
            ghark.wake.WakeFlag(triggers=(("closed", ("owner/repo#13",)),)),
            overdue=False,
        )
        assert closed is not None
        self.assertIn("PRs closed without merging: owner/repo#13.", closed)
        self.assertIn("Call pending_events and report the PR outcomes.", closed)
        self.assertNotIn("review requests", closed)

        both_outcomes = ghark.wake.wake_message(
            ghark.wake.WakeFlag(
                triggers=(
                    ("merged", ("owner/repo#12",)),
                    ("closed", ("owner/repo#13",)),
                )
            ),
            overdue=False,
        )
        assert both_outcomes is not None
        self.assertIn(
            "Merged PRs: owner/repo#12. PRs closed without merging: owner/repo#13.",
            both_outcomes,
        )
        self.assertNotIn("review requests", both_outcomes)

        combined = ghark.wake.wake_message(
            ghark.wake.WakeFlag(
                triggers=(
                    ("review", ("owner/repo#14",)),
                    ("merged", ("owner/repo#12",)),
                    ("closed", ("owner/repo#13",)),
                )
            ),
            overdue=False,
        )
        assert combined is not None
        self.assertIn("Merged PRs: owner/repo#12.", combined)
        self.assertIn("PRs closed without merging: owner/repo#13.", combined)
        self.assertIn("Address the review requests on owner/repo#14.", combined)

    def test_overdue_waiter_asks_to_re_arm(self) -> None:
        message = ghark.wake.wake_message(None, overdue=True)

        assert message is not None
        self.assertIn("re-arm", message)

    def test_nothing_flagged_keeps_waiting(self) -> None:
        self.assertIsNone(ghark.wake.wake_message(None, overdue=False))
        self.assertIsNone(ghark.wake.wake_message(ghark.wake.WakeFlag(), overdue=False))

    def test_data_driven_wake_messages_for_all_triggers_and_combinations(self) -> None:
        cases = (
            (
                ghark.models.WakeTrigger.CI_FAILURE,
                "CI checks failed on owner/repo#12.",
                "inspect and address them",
            ),
            (
                ghark.models.WakeTrigger.CONFLICT,
                "Merge conflicts detected on owner/repo#12.",
                "inspect and address them",
            ),
            (
                ghark.models.WakeTrigger.COMMENT_EDITED,
                "Reviewer edited comments on owner/repo#12.",
                "inspect and address them",
            ),
            (
                ghark.models.WakeTrigger.APPROVED,
                "Approved PRs: owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.CI_SUCCESS,
                "CI checks passed on owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.BEHIND,
                "PRs behind base branch: owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.REOPENED,
                "Reopened PRs: owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.REVIEW_REQUESTED,
                "Review requested on owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.READY_FOR_REVIEW,
                "Marked ready for review: owner/repo#12.",
                "for details",
            ),
            (
                ghark.models.WakeTrigger.LABELED,
                "Labeled PRs: owner/repo#12.",
                "for details",
            ),
        )
        for trigger, expected_phrase, expected_cta in cases:
            with self.subTest(trigger=trigger):
                flag = ghark.wake.WakeFlag(triggers=((trigger, ("owner/repo#12",)),))
                message = ghark.wake.wake_message(flag, overdue=False)
                assert message is not None
                self.assertIn(expected_phrase, message)
                self.assertIn("pending_events", message)
                self.assertIn(expected_cta, message)

        unknown = ghark.wake.wake_message(
            ghark.wake.WakeFlag(triggers=(("future_trigger", ("owner/repo#9",)),)),
            overdue=False,
        )
        assert unknown is not None
        self.assertIn("PR activity (future_trigger): owner/repo#9.", unknown)
        self.assertIn("pending_events", unknown)

        combined = ghark.wake.wake_message(
            ghark.wake.WakeFlag(
                triggers=(
                    (ghark.models.WakeTrigger.CONFLICT, ("owner/repo#2",)),
                    (ghark.models.WakeTrigger.CI_FAILURE, ("owner/repo#1",)),
                    (ghark.models.WakeTrigger.REVIEW, ("owner/repo#3",)),
                )
            ),
            overdue=False,
        )
        assert combined is not None
        self.assertIn(
            "CI checks failed on owner/repo#1. "
            "Merge conflicts detected on owner/repo#2.",
            combined,
        )
        self.assertIn("Address the review requests on owner/repo#3.", combined)

        outcome_and_action = ghark.wake.wake_message(
            ghark.wake.WakeFlag(
                triggers=(
                    (ghark.models.WakeTrigger.MERGED, ("owner/repo#1",)),
                    (ghark.models.WakeTrigger.CI_FAILURE, ("owner/repo#2",)),
                )
            ),
            overdue=False,
        )
        assert outcome_and_action is not None
        self.assertIn("Merged PRs: owner/repo#1.", outcome_and_action)
        self.assertIn("CI checks failed on owner/repo#2.", outcome_and_action)
        self.assertIn(
            "report the PR outcomes and address the active issues", outcome_and_action
        )

        empty_trigger_flag = ghark.wake.WakeFlag(triggers=(("review", ()),))
        self.assertIsNone(ghark.wake.wake_message(empty_trigger_flag, overdue=False))
        rearm = ghark.wake.wake_message(empty_trigger_flag, overdue=True)
        assert rearm is not None
        self.assertIn("re-arm", rearm)

    def test_trigger_specs_cover_every_wake_trigger(self) -> None:
        self.assertEqual(set(ghark.wake._TRIGGER_SPECS), set(ghark.models.WakeTrigger))
        for trigger in ghark.models.WakeTrigger:
            with self.subTest(trigger=trigger):
                flag = ghark.wake.WakeFlag(triggers=((trigger, ("owner/repo#7",)),))
                message = ghark.wake.wake_message(flag, overdue=False)
                assert message is not None
                self.assertIn("owner/repo#7", message)
                self.assertIn("pending_events", message)

    def test_parse_lease_handles_json_extra_keys_and_legacy_lines(self) -> None:
        self.assertEqual(
            ghark.wake._parse_lease(
                json.dumps(
                    {
                        "version": ghark.wake.LEASE_VERSION,
                        "pid": 1234,
                        "ancestors": [4242, 999],
                        "extra": "ignored",
                    }
                )
            ),
            (1234, (4242, 999)),
        )
        self.assertEqual(
            ghark.wake._parse_lease(
                json.dumps(
                    {
                        "version": ghark.wake.LEASE_VERSION,
                        "pid": True,
                        "ancestors": [10, True, 0, -5, "x", 20],
                    }
                )
            ),
            (None, (10, 20)),
        )
        self.assertEqual(
            ghark.wake._parse_lease(
                json.dumps(
                    {"version": ghark.wake.LEASE_VERSION, "pid": 1, "ancestors": [10]}
                )
            ),
            (None, (10,)),
        )
        self.assertEqual(
            ghark.wake._parse_lease(
                json.dumps({"version": 999, "pid": 1234, "ancestors": [4242]})
            ),
            (None, ()),
        )
        self.assertEqual(
            ghark.wake._parse_lease(
                json.dumps({"version": True, "pid": 1234, "ancestors": [4242]})
            ),
            (None, ()),
        )
        self.assertEqual(ghark.wake._parse_lease("4242\n999\n"), (None, (4242, 999)))
        self.assertEqual(ghark.wake._parse_lease("999\n"), (None, (999,)))
        self.assertEqual(ghark.wake._parse_lease(""), (None, ()))

    def test_margin_is_a_tenth_of_the_timeout_up_to_five_minutes(self) -> None:
        self.assertEqual(ghark.wake.wake_after(86_400), 86_100)
        self.assertEqual(ghark.wake.wake_after(600), 540)
        self.assertEqual(ghark.wake.wake_after(30), 27)

    def test_unusable_timeout_falls_back_to_the_default(self) -> None:
        default = ghark.wake.DEFAULT_TIMEOUT
        for argv in (["hook"], ["hook", "soon"], ["hook", "nan"], ["hook", "-5"]):
            with self.subTest(argv=argv):
                self.assertEqual(ghark.wake.hook_timeout(argv), default)
        self.assertEqual(ghark.wake.hook_timeout(["hook", "600"]), 600)

    def test_claude_pid_comes_from_the_environment(self) -> None:
        cases = [({"CLAUDE_PID": "11585"}, 11585), ({}, None)]
        cases += [
            ({"CLAUDE_PID": bad}, None)
            for bad in ("", "1", "0", "-3", "x", "²", "\u0661\u0662\u0663")
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(ghark.wake.claude_pid(env), expected)

    def test_unicode_digits_do_not_crash_pid_parsers(self) -> None:
        self.assertEqual(
            ghark.wake._parse_lease("²\n4242\n\u0661\u0662\u0663\n999\n"),
            (None, (4242, 999)),
        )
        self.assertEqual(ghark.wake._parse_lease("²\n999\n"), (None, (999,)))
        completed = subprocess.CompletedProcess(["ps"], 0, stdout="²\n", stderr="")
        with mock.patch.object(ghark.wake.subprocess, "run", return_value=completed):
            self.assertEqual(ghark.wake._parent_pid(1234), 0)

    def test_session_id_validation_helpers_reject_non_ascii_and_paths(self) -> None:
        for good in ("s1", "abc-123_XYZ", "a" * 128):
            with self.subTest(good=good):
                self.assertTrue(ghark.models.is_valid_session_id(good))
                self.assertEqual(ghark.models.validate_session_id(good), good)
        for bad in ("", "../escape", "a/b", "bad.name", "café", "x" * 129):
            with self.subTest(bad=bad):
                self.assertFalse(ghark.models.is_valid_session_id(bad))
                with self.assertRaises(ValueError):
                    ghark.models.validate_session_id(bad)

    def test_server_ancestors_stop_at_depth_and_at_init(self) -> None:
        parents = {
            100: 200,
            200: 300,
            300: 400,
            400: 500,
            500: 600,
            600: 700,
            700: 800,
            50: 1,
            70: 71,
            71: 70,
        }
        with mock.patch.object(ghark.wake, "_parent_pid", parents.__getitem__):
            with mock.patch.object(ghark.wake.os, "getppid", return_value=100):
                self.assertEqual(
                    ghark.wake.server_ancestors(), (100, 200, 300, 400, 500, 600)
                )
            with mock.patch.object(ghark.wake.os, "getppid", return_value=50):
                self.assertEqual(ghark.wake.server_ancestors(), (50,))
            with mock.patch.object(ghark.wake.os, "getppid", return_value=70):
                self.assertEqual(ghark.wake.server_ancestors(), (70, 71))

    def test_exclusive_retries_if_locked_file_was_unlinked_during_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "race.alive"
            path.write_text("old\n", encoding="utf-8")
            unlinked = False
            real_lock = ghark.wake._lock

            def unlink_once(lock: Any, deadline: float) -> bool:
                nonlocal unlinked
                won = real_lock(lock, deadline)
                if won and not unlinked:
                    unlinked = True
                    path.unlink()
                return won

            with (
                mock.patch.object(ghark.wake, "_lock", side_effect=unlink_once),
                ghark.wake._exclusive(path) as held,
            ):
                self.assertIsNotNone(held)
                assert held is not None
                self.assertTrue(path.exists())
                self.assertEqual(os.fstat(held.fileno()).st_ino, path.stat().st_ino)

    def test_served_session_prefers_shallowest_matching_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            with (
                ghark.wake.server_lease(
                    "deep-session", (10, 20, 999), pid=101, state_dir=state_dir
                ),
                ghark.wake.server_lease(
                    "near-session", (30, 999), pid=102, state_dir=state_dir
                ),
            ):
                served = ghark.wake._served_session(
                    "resumed-session", 999, state_dir=state_dir
                )
            self.assertIsNotNone(served)
            assert served is not None
            self.assertEqual(served.session, "near-session")

    def test_server_ancestors_of_this_process(self) -> None:
        ancestors = ghark.wake.server_ancestors()

        self.assertEqual(ancestors[0], os.getppid())
        self.assertLessEqual(len(ancestors), ghark.wake.ANCESTOR_DEPTH)

    def test_parent_pid_closes_stdin(self) -> None:
        completed = subprocess.CompletedProcess(["ps"], 0, stdout="4242\n", stderr="")
        with mock.patch.object(
            ghark.wake.subprocess, "run", return_value=completed
        ) as run:
            self.assertEqual(ghark.wake._parent_pid(1234), 4242)

        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_session_id_comes_from_the_event_then_the_environment(self) -> None:
        environ = {"CLAUDE_CODE_SESSION_ID": "from-env"}
        cases = [
            ({"session_id": "from-event"}, environ, "from-event"),
            ({"session_id": "../escape"}, environ, "from-env"),
            (None, environ, "from-env"),
            ({}, {"CLAUDE_CODE_SESSION_ID": "a/b"}, None),
            ({}, {}, None),
        ]
        for event, env, expected in cases:
            with self.subTest(event=event, env=env):
                self.assertEqual(ghark.wake.hook_session_id(event, env), expected)


class WaiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = _isolated_state(self)
        for name, value in (("POLL_SECONDS", 0.01), ("SERVER_GRACE", 0.2)):
            self.enterContext(mock.patch.object(ghark.wake, name, value))

    def test_flag_under_a_live_server_wakes_with_its_prs(self) -> None:
        with ghark.wake.server_lease("s1"):
            ghark.wake.raise_flag("s1", {"review": [_pr(12), _pr(13)]})

            message = ghark.wake.wait("s1", _never())

        assert message is not None
        self.assertIn("owner/repo#12, owner/repo#13", message)

    def test_flag_without_a_server_is_stale_and_ignored(self) -> None:
        ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

        self.assertIsNone(ghark.wake.wait("s1", _never()))

    def test_waiter_exits_quietly_once_the_server_is_gone(self) -> None:
        started = time.monotonic()

        self.assertIsNone(ghark.wake.wait("s1", _never()))
        self.assertGreaterEqual(time.monotonic() - started, ghark.wake.SERVER_GRACE)

    def test_overdue_waiter_wakes_to_re_arm(self) -> None:
        with ghark.wake.server_lease("s1"):
            message = ghark.wake.wait("s1", time.monotonic())

        assert message is not None
        self.assertIn("re-arm", message)

    def test_second_waiter_for_a_session_returns_at_once(self) -> None:
        with (
            ghark.wake.server_lease("s1"),
            ghark.wake._exclusive(ghark.wake._session_file("s1", ".waiter")),
        ):
            ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

            self.assertIsNone(ghark.wake.wait("s1", _never()))

    def test_lease_lowers_a_stale_flag_on_entry_and_on_exit(self) -> None:
        flag = ghark.wake.pending_flag("s1")
        ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

        with ghark.wake.server_lease("s1"):
            self.assertFalse(flag.exists())
            ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

        self.assertFalse(flag.exists())

    def test_resumed_session_finds_its_server_through_claude_pid(self) -> None:
        with ghark.wake.server_lease("started-as", ancestors=(4242, 999)):
            ghark.wake.raise_flag("started-as", {"review": [_pr(12)]})

            message = ghark.wake.wait("resumed-as", _never(), claude=999)

        assert message is not None
        self.assertIn("owner/repo#12", message)

    def test_fallback_lease_is_cached_across_ticks(self) -> None:
        real_glob = pathlib.Path.glob
        glob_calls = 0

        def spy_glob(path: pathlib.Path, pattern: str) -> Any:
            nonlocal glob_calls
            glob_calls += 1
            return real_glob(path, pattern)

        ticks = 0

        def fake_sleep(_seconds: float) -> None:
            nonlocal ticks
            ticks += 1
            if ticks == 3:
                ghark.wake.raise_flag("started-as", {"review": [_pr(12)]})

        with (
            ghark.wake.server_lease("started-as", ancestors=(4242, 999)),
            mock.patch.object(pathlib.Path, "glob", spy_glob),
            mock.patch.object(
                ghark.wake,
                "_live_lease",
                wraps=ghark.wake._live_lease,
            ) as live_lease,
            mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep),
        ):
            message = ghark.wake.wait("resumed-as", _never(), claude=999)

        assert message is not None
        self.assertIn("owner/repo#12", message)
        self.assertEqual(ticks, 3)
        self.assertEqual(glob_calls, 1)
        cached_checks = [
            call.args[0]
            for call in live_lease.call_args_list
            if call.args == ("started-as",)
        ]
        self.assertEqual(len(cached_checks), 4)

    def test_fallback_lease_rescans_when_cached_lease_drops(self) -> None:
        real_glob = pathlib.Path.glob
        glob_calls = 0

        def spy_glob(path: pathlib.Path, pattern: str) -> Any:
            nonlocal glob_calls
            glob_calls += 1
            return real_glob(path, pattern)

        ticks = 0
        with contextlib.ExitStack() as stack:
            first_stack = contextlib.ExitStack()
            first_stack.enter_context(
                ghark.wake.server_lease("started-as", ancestors=(4242, 999))
            )
            stack.push(first_stack)

            def fake_sleep(_seconds: float) -> None:
                nonlocal ticks
                ticks += 1
                if ticks == 1:
                    first_stack.close()
                    stack.enter_context(
                        ghark.wake.server_lease("replacement", ancestors=(4242, 999))
                    )
                elif ticks == 2:
                    ghark.wake.raise_flag("replacement", {"review": [_pr(34)]})

            with (
                mock.patch.object(pathlib.Path, "glob", spy_glob),
                mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep),
            ):
                message = ghark.wake.wait("resumed-as", _never(), claude=999)

        assert message is not None
        self.assertIn("owner/repo#34", message)
        self.assertEqual(ticks, 2)
        self.assertEqual(glob_calls, 2)

    def test_wait_switches_from_cached_fallback_to_own_session_lease(self) -> None:
        real_glob = pathlib.Path.glob
        glob_calls = 0

        def spy_glob(path: pathlib.Path, pattern: str) -> Any:
            nonlocal glob_calls
            glob_calls += 1
            return real_glob(path, pattern)

        ticks = 0
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                ghark.wake.server_lease("started-as", ancestors=(4242, 999))
            )

            def fake_sleep(_seconds: float) -> None:
                nonlocal ticks
                ticks += 1
                if ticks == 1:
                    stack.enter_context(ghark.wake.server_lease("resumed-as"))
                    ghark.wake.raise_flag("resumed-as", {"review": [_pr(56)]})

            with (
                mock.patch.object(pathlib.Path, "glob", spy_glob),
                mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep),
            ):
                message = ghark.wake.wait("resumed-as", _never(), claude=999)

        assert message is not None
        self.assertIn("owner/repo#56", message)
        self.assertEqual(ticks, 1)
        self.assertEqual(glob_calls, 1)

    def test_cached_fallback_rejects_lease_reacquired_by_another_claude(self) -> None:
        real_sleep = time.sleep
        ticks = 0
        with contextlib.ExitStack() as stack:
            first_stack = contextlib.ExitStack()
            first_stack.enter_context(
                ghark.wake.server_lease("started-as", ancestors=(999,))
            )
            stack.push(first_stack)

            def fake_sleep(seconds: float) -> None:
                nonlocal ticks
                ticks += 1
                if ticks == 1:
                    first_stack.close()
                    stack.enter_context(
                        ghark.wake.server_lease("started-as", ancestors=(888,))
                    )
                    ghark.wake.raise_flag("started-as", {"review": [_pr(99)]})
                real_sleep(seconds)

            with mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep):
                message = ghark.wake.wait("resumed-as", _never(), claude=999)

        self.assertIsNone(message)
        self.assertGreaterEqual(ticks, 1)

    def test_cached_fallback_switches_when_reacquired_by_other_and_new_server_joins(
        self,
    ) -> None:
        ticks = 0
        with contextlib.ExitStack() as stack:
            first_stack = contextlib.ExitStack()
            first_stack.enter_context(
                ghark.wake.server_lease("started-as", ancestors=(999,))
            )
            stack.push(first_stack)

            def fake_sleep(_seconds: float) -> None:
                nonlocal ticks
                ticks += 1
                if ticks == 1:
                    first_stack.close()
                    stack.enter_context(
                        ghark.wake.server_lease("started-as", ancestors=(888,))
                    )
                    ghark.wake.raise_flag("started-as", {"review": [_pr(99)]})
                    stack.enter_context(
                        ghark.wake.server_lease("replacement", ancestors=(999,))
                    )
                    ghark.wake.raise_flag("replacement", {"review": [_pr(42)]})

            with mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep):
                message = ghark.wake.wait("resumed-as", _never(), claude=999)

        assert message is not None
        self.assertIn("owner/repo#42", message)
        self.assertNotIn("owner/repo#99", message)
        self.assertEqual(ticks, 1)

    def test_stray_lease_directory_and_unreadable_state_dir_do_not_crash(self) -> None:
        state_dir = ghark.wake.ghark_state_dir()
        (state_dir / "bad.alive").mkdir(parents=True, exist_ok=True)

        self.assertIsNone(ghark.wake._live_lease("bad"))
        self.assertIsNone(ghark.wake._served_session("bad", 999))
        with ghark.wake.server_lease("started-as", ancestors=(999,)):
            served = ghark.wake._served_session("resumed-as", 999)
            assert served is not None
            self.assertEqual(served.session, "started-as")

        with mock.patch.object(
            pathlib.Path, "glob", side_effect=PermissionError("denied")
        ):
            self.assertIsNone(ghark.wake._served_session("resumed-as", 999))

    def test_served_session_ignores_cached_fallback_when_claude_is_none(self) -> None:
        with ghark.wake.server_lease("started-as", ancestors=(999,)):
            self.assertIsNone(
                ghark.wake._served_session("resumed-as", None, cached="started-as")
            )
            with ghark.wake.server_lease("resumed-as"):
                served = ghark.wake._served_session(
                    "resumed-as", None, cached="started-as"
                )
                assert served is not None
                self.assertEqual(served.session, "resumed-as")

    def test_fallback_scan_skips_invalid_session_id_lease_filenames(self) -> None:
        state_dir = ghark.wake.ghark_state_dir()
        state_dir.mkdir(parents=True, exist_ok=True)
        bad_lease = state_dir / "bad.name.alive"
        with ghark.wake._exclusive(bad_lease) as lock:
            assert lock is not None
            lock.write("999\n")
            lock.flush()

            self.assertIsNone(ghark.wake._served_session("resumed-as", 999))

    def test_another_claude_processes_server_is_not_ours(self) -> None:
        with ghark.wake.server_lease("other", ancestors=(4242, 888)):
            ghark.wake.raise_flag("other", {"review": [_pr(12)]})

            self.assertIsNone(ghark.wake.wait("resumed-as", _never(), claude=999))

    def test_a_dead_servers_ancestors_are_ignored(self) -> None:
        with ghark.wake.server_lease("dead", ancestors=(999,)):
            pass
        ghark.wake.raise_flag("dead", {"review": [_pr(12)]})

        self.assertIsNone(ghark.wake.wait("resumed-as", _never(), claude=999))

    def test_lease_records_ancestors_only_when_held(self) -> None:
        lease = ghark.wake._session_file("s1", ".alive")
        with (
            mock.patch.object(ghark.wake, "LEASE_WAIT", 0),
            ghark.wake.server_lease("s1", ancestors=(10, 20)),
        ):
            live = ghark.wake._live_lease("s1")
            assert live is not None
            self.assertEqual(live.ancestors, (10, 20))
            self.assertEqual(
                ghark.wake._parse_lease(lease.read_text(encoding="utf-8")),
                (os.getpid(), (10, 20)),
            )
            with ghark.wake.server_lease("s1", ancestors=(30,)):
                live = ghark.wake._live_lease("s1")
                assert live is not None
                self.assertEqual(live.ancestors, (10, 20))
        with ghark.wake.server_lease("s1", ancestors=(30,)):
            live = ghark.wake._live_lease("s1")
            assert live is not None
            self.assertEqual(live.ancestors, (30,))

    def test_server_lease_teardown_clear_flag_oserror_logs_warning(self) -> None:
        with (
            self.assertLogs("ghark", "WARNING") as logs,
            mock.patch.object(
                ghark.wake, "clear_flag", side_effect=[None, OSError("disk error")]
            ),
            ghark.wake.server_lease("s1"),
        ):
            pass
        self.assertTrue(
            any("Could not clear wake flag" in line for line in logs.output)
        )

    def test_second_lease_does_not_clobber_live_servers_flag(self) -> None:
        flag = ghark.wake.pending_flag("s1")
        expected = {
            "version": ghark.wake.FLAG_VERSION,
            "lease_pid": os.getpid(),
            "triggers": {"review": ["owner/repo#12"]},
        }
        with (
            mock.patch.object(ghark.wake, "LEASE_WAIT", 0),
            ghark.wake.server_lease("s1", ancestors=(10, 20)) as first_held,
        ):
            self.assertTrue(first_held)
            ghark.wake.raise_flag("s1", {"review": [_pr(12)]})
            with (
                self.assertLogs("ghark", "WARNING"),
                ghark.wake.server_lease("s1", ancestors=(30,)) as second_held,
            ):
                self.assertFalse(second_held)
                self.assertTrue(flag.exists())
                self.assertEqual(json.loads(flag.read_text()), expected)
            self.assertTrue(flag.exists())
            self.assertEqual(json.loads(flag.read_text()), expected)

        self.assertFalse(flag.exists())

    def test_raise_flag_leaves_no_staging_file(self) -> None:
        ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

        names = [path.name for path in ghark.wake.ghark_state_dir().iterdir()]
        self.assertEqual(names, ["s1.pending"])

    def test_raise_flag_formats_outcomes_and_review_requests(self) -> None:
        flag = ghark.wake.pending_flag("s1")

        ghark.wake.raise_flag("s1", {"merged": [_pr(12)]})
        self.assertEqual(
            json.loads(flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"merged": ["owner/repo#12"]},
            },
        )

        ghark.wake.raise_flag("s1", {"closed": [_pr(13)]})
        self.assertEqual(
            json.loads(flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {"closed": ["owner/repo#13"]},
            },
        )

        ghark.wake.raise_flag(
            "s1",
            {
                "review": [_pr(14), _pr(15)],
                "merged": [_pr(12)],
                "closed": [_pr(13)],
            },
        )
        self.assertEqual(
            json.loads(flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {
                    "review": ["owner/repo#14", "owner/repo#15"],
                    "merged": ["owner/repo#12"],
                    "closed": ["owner/repo#13"],
                },
            },
        )

        with ghark.wake.server_lease("s1"):
            ghark.wake.raise_flag(
                "s1",
                {
                    "review": [_pr(14)],
                    "merged": [_pr(12)],
                    "closed": [_pr(13)],
                },
            )
            message = ghark.wake.wait("s1", _never())

        assert message is not None
        self.assertIn("Merged PRs: owner/repo#12.", message)
        self.assertIn("PRs closed without merging: owner/repo#13.", message)
        self.assertIn("Address the review requests on owner/repo#14.", message)

    def test_raise_flag_supports_generic_triggers_mapping_and_deduplicates(
        self,
    ) -> None:
        flag = ghark.wake.pending_flag("s1")
        ghark.wake.raise_flag(
            "s1",
            {
                ghark.models.WakeTrigger.CI_FAILURE: (_pr(12), _pr(12)),
                ghark.models.WakeTrigger.CONFLICT: (_pr(13),),
                ghark.models.WakeTrigger.REVIEW: (_pr(14), _pr(15), _pr(14)),
                ghark.models.WakeTrigger.LABELED: (),
            },
        )
        self.assertEqual(
            json.loads(flag.read_text()),
            {
                "version": ghark.wake.FLAG_VERSION,
                "lease_pid": os.getpid(),
                "triggers": {
                    "ci_failure": ["owner/repo#12"],
                    "conflict": ["owner/repo#13"],
                    "review": ["owner/repo#14", "owner/repo#15"],
                },
            },
        )

    def test_read_flag_tolerates_extra_keys_and_ignores_corrupt_or_wrong_version(
        self,
    ) -> None:
        flag = ghark.wake.pending_flag("s1")
        flag.parent.mkdir(parents=True, exist_ok=True)

        flag.write_text(
            json.dumps(
                {
                    "version": ghark.wake.FLAG_VERSION,
                    "lease_pid": 200,
                    "triggers": {
                        "review": ["owner/repo#12", "", 42],
                        "empty": [],
                        "bad_list": "not-a-list",
                    },
                    "future_field": {"nested": True},
                }
            ),
            encoding="utf-8",
        )
        parsed = ghark.wake._read_flag("s1", expected_pid=200)
        self.assertEqual(
            parsed,
            ghark.wake.WakeFlag(
                lease_pid=200, triggers=(("review", ("owner/repo#12",)),)
            ),
        )

        for raw in (
            "not json",
            "[]",
            "owner/repo#12\n",
            json.dumps({"version": 2, "lease_pid": 200, "triggers": {"review": ["a"]}}),
            json.dumps(
                {"version": True, "lease_pid": 200, "triggers": {"review": ["a"]}}
            ),
            json.dumps({"version": 1, "lease_pid": 200, "triggers": ["a"]}),
            json.dumps({"version": 1, "lease_pid": 200, "triggers": {}}),
            json.dumps(
                {"version": 1, "lease_pid": True, "triggers": {"review": ["a"]}}
            ),
            json.dumps(
                {"version": 1, "lease_pid": None, "triggers": {"review": ["a"]}}
            ),
            json.dumps({"version": 1, "lease_pid": 0, "triggers": {"review": ["a"]}}),
            json.dumps({"version": 1, "lease_pid": 1, "triggers": {"review": ["a"]}}),
        ):
            with self.subTest(raw=raw):
                flag.write_text(raw, encoding="utf-8")
                self.assertIsNone(ghark.wake._read_flag("s1", expected_pid=200))

        flag.write_text(
            json.dumps(
                {
                    "version": ghark.wake.FLAG_VERSION,
                    "lease_pid": 200,
                    "triggers": {"review": ["owner/repo#12"]},
                }
            ),
            encoding="utf-8",
        )
        for bad_expected in (None, True, 0, 1, -5):
            with self.subTest(expected_pid=bad_expected):
                self.assertIsNone(
                    ghark.wake._read_flag("s1", expected_pid=bad_expected)
                )

    def test_stale_lease_pid_mismatch_does_not_wake_until_matching_pid_flags(
        self,
    ) -> None:
        ticks = 0

        def fake_sleep(_seconds: float) -> None:
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                ghark.wake.raise_flag("s1", {"review": [_pr(99)]}, lease_pid=200)

        with ghark.wake.server_lease("s1", pid=200):
            # Simulate a stale flag from an older dead server (pid=100).
            ghark.wake.raise_flag("s1", {"review": [_pr(12)]}, lease_pid=100)
            self.assertIsNone(ghark.wake._read_flag("s1", expected_pid=200))

            with mock.patch.object(ghark.wake.time, "sleep", side_effect=fake_sleep):
                message = ghark.wake.wait("s1", _never())

        assert message is not None
        self.assertEqual(ticks, 2)
        self.assertIn("owner/repo#99", message)
        self.assertNotIn("owner/repo#12", message)

    def test_legacy_alive_lease_parses_ancestors_without_trusting_unverified_flag(
        self,
    ) -> None:
        lease_path = ghark.wake._session_file("legacy", ".alive")
        with ghark.wake._exclusive(lease_path) as lock:
            assert lock is not None
            lock.seek(0)
            lock.truncate(0)
            lock.write("4242\n999\n")
            lock.flush()

            self.assertEqual(
                ghark.wake._parse_lease(lease_path.read_text(encoding="utf-8")),
                (None, (4242, 999)),
            )
            served = ghark.wake._served_session("resumed-as", 999)
            assert served is not None
            self.assertEqual(served.session, "legacy")
            self.assertIsNone(served.pid)
            self.assertEqual(served.ancestors, (4242, 999))

            ghark.wake.raise_flag("legacy", {"review": [_pr(12)]}, lease_pid=555)
            self.assertIsNone(ghark.wake._read_flag("legacy", expected_pid=served.pid))
            message = ghark.wake.wait("resumed-as", time.monotonic(), claude=999)

        assert message is not None
        self.assertIn("re-arm", message)
        self.assertNotIn("owner/repo#12", message)

    def test_legacy_alive_lease_wakes_on_legacy_plain_text_pending_flag(self) -> None:
        lease_path = ghark.wake._session_file("legacy-up", ".alive")
        with ghark.wake._exclusive(lease_path) as lock:
            assert lock is not None
            lock.seek(0)
            lock.truncate(0)
            lock.write("4242\n999\n")
            lock.flush()

            flag_path = ghark.wake.pending_flag("legacy-up")
            flag_path.write_text(
                "owner/repo#12\nmerged: owner/repo#15\nclosed: owner/repo#18\n",
                encoding="utf-8",
            )
            message = ghark.wake.wait("legacy-up", _never())

        assert message is not None
        self.assertIn("owner/repo#12", message)
        self.assertIn("Merged PRs: owner/repo#15", message)
        self.assertIn("PRs closed without merging: owner/repo#18", message)

        # A modern JSON lease must NOT accept a legacy plain-text flag.
        with ghark.wake.server_lease("modern", pid=333):
            ghark.wake.pending_flag("modern").write_text(
                "owner/repo#12\n", encoding="utf-8"
            )
            modern_msg = ghark.wake.wait("modern", time.monotonic())
        assert modern_msg is not None
        self.assertIn("re-arm", modern_msg)
        self.assertNotIn("owner/repo#12", modern_msg)

    def test_wait_does_not_trust_flag_under_empty_corrupt_or_v2_lease(self) -> None:
        for label, contents in (
            ("empty", ""),
            ("corrupt", "{bad json"),
            ("v2", json.dumps({"version": 2, "pid": 555, "ancestors": []}) + "\n"),
        ):
            with self.subTest(lease=label):
                lease_path = ghark.wake._session_file("s1", ".alive")
                with ghark.wake._exclusive(lease_path) as lock:
                    assert lock is not None
                    lock.seek(0)
                    lock.truncate(0)
                    lock.write(contents)
                    lock.flush()

                    ghark.wake.raise_flag("s1", {"review": [_pr(12)]}, lease_pid=555)
                    message = ghark.wake.wait("s1", time.monotonic())

                assert message is not None
                self.assertIn("re-arm", message)
                self.assertNotIn("owner/repo#12", message)

    def test_invalid_session_id_rejected_across_entrypoints(self) -> None:
        for bad in ("", "../escape", "a/b", "bad.name", "café", "x" * 129):
            with self.subTest(session=bad):
                with self.assertRaises(ValueError):
                    ghark.wake.pending_flag(bad)
                with self.assertRaises(ValueError):
                    ghark.wake.clear_flag(bad)
                with self.assertRaises(ValueError), ghark.wake.server_lease(bad):
                    pass
                with self.assertRaises(ValueError):
                    ghark.wake.wait(bad, _never())
                with self.assertRaises(ValueError):
                    ghark.wake.raise_flag(bad, {"review": [_pr(12)]})

    def test_raise_flag_and_server_lease_validate_triggers_and_pid(self) -> None:
        for empty in ({}, {"review": (), "merged": []}):
            with self.subTest(triggers=empty), self.assertRaises(ValueError):
                ghark.wake.raise_flag("s1", empty)
        for bad_pid in (True, False, 0, 1, -5):
            with self.subTest(pid=bad_pid):
                with self.assertRaises(ValueError):
                    ghark.wake.raise_flag(
                        "s1", {"review": [_pr(12)]}, lease_pid=bad_pid
                    )
                with (
                    self.assertRaises(ValueError),
                    ghark.wake.server_lease("s1", pid=bad_pid),
                ):
                    pass

    def test_explicit_state_dir_isolates_wake_files_from_xdg_env(self) -> None:
        default_dir = ghark.wake.ghark_state_dir()
        with tempfile.TemporaryDirectory() as custom_tmp:
            custom_dir = pathlib.Path(custom_tmp) / "custom-state"
            self.assertEqual(
                ghark.wake.pending_flag("s1", state_dir=custom_dir),
                custom_dir / "s1.pending",
            )
            with ghark.wake.server_lease("s1", ancestors=(999,), state_dir=custom_dir):
                self.assertIsNotNone(ghark.wake._live_lease("s1", state_dir=custom_dir))
                self.assertIsNone(ghark.wake._live_lease("s1"))
                ghark.wake.raise_flag("s1", {"review": [_pr(12)]}, state_dir=custom_dir)
                message = ghark.wake.wait(
                    "resumed", _never(), claude=999, state_dir=custom_dir
                )
                self.assertIsNotNone(message)
                assert message is not None
                self.assertIn("owner/repo#12", message)
                ghark.wake.clear_flag("s1", state_dir=custom_dir)
                self.assertFalse((custom_dir / "s1.pending").exists())

            old = time.time() - ghark.wake.ABANDONED_AGE - 1
            stale = custom_dir / "old.pending"
            stale.touch()
            os.utime(stale, (old, old))
            ghark.wake.sweep_state(time.time(), state_dir=custom_dir)
            self.assertFalse(stale.exists())
            self.assertFalse(default_dir.exists())

    def test_wake_module_imports_only_stdlib_and_models(self) -> None:
        script = (
            "import sys, ghark.wake; "
            "forbidden = {'httpx', 'mcp', 'anyio', 'ghark.config', "
            "'ghark.git', 'ghark.gh', 'ghark.gh.client', 'ghark.gh.gql', "
            "'ghark.gh.schema', 'ghark.session', 'ghark.store', 'ghark.watcher'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=30)

    def test_sweep_deletes_only_old_unlocked_files(self) -> None:
        # Missing state directory is tolerated cleanly.
        ghark.wake.sweep_state(time.time())

        directory = ghark.wake.ghark_state_dir()
        directory.mkdir(parents=True)
        names = [
            "old.pending",
            "old.waiter",
            "old.state.json",
            "old.alive",
            ".foo.state.json.123.tmp",
            "held.alive",
            "held.state.json",
            "recent.alive",
            "recent.state.json",
            "recent.pending",
            "new.pending",
            "new.state.json",
            "ghark.log",
            "other.json",
        ]
        for name in names:
            (directory / name).touch()
        old = time.time() - ghark.wake.ABANDONED_AGE - 1
        for name in (
            "old.pending",
            "old.waiter",
            "old.state.json",
            "old.alive",
            ".foo.state.json.123.tmp",
            "held.alive",
            "held.state.json",
            "recent.state.json",
            "recent.pending",
            "ghark.log",
            "other.json",
        ):
            os.utime(directory / name, (old, old))

        with ghark.wake.server_lease("held"):
            # Re-create an old held.pending while the lease is held (server_lease
            # clears stale flags on entry) and backdate held.alive too.
            held_pending = directory / "held.pending"
            held_pending.touch()
            os.utime(held_pending, (old, old))
            os.utime(directory / "held.alive", (old, old))

            ghark.wake.sweep_state(time.time())

            self.assertTrue((directory / "held.state.json").exists())
            self.assertTrue(held_pending.exists())

        remaining = sorted(path.name for path in directory.iterdir())
        self.assertEqual(
            remaining,
            [
                "ghark.log",
                "held.alive",
                "held.state.json",
                "new.pending",
                "new.state.json",
                "other.json",
                "recent.alive",
                "recent.pending",
                "recent.state.json",
            ],
        )


class WakeHookEntryPointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = _isolated_state(self)

    def test_hook_exits_2_with_the_message_on_stderr(self) -> None:
        with ghark.wake.server_lease("s1"):
            ghark.wake.raise_flag("s1", {"review": [_pr(12)]})

            result = _run_wake_hook({"session_id": "s1"}, self.env)

        self.assertEqual(result.returncode, ghark.wake.WAKE)
        self.assertIn("owner/repo#12", result.stderr)

    def test_hook_with_a_changed_session_id_wakes_through_claude_pid(self) -> None:
        with ghark.wake.server_lease("started-as", ancestors=(4242, 999)):
            ghark.wake.raise_flag("started-as", {"review": [_pr(12)]})

            env = dict(self.env, CLAUDE_PID="999")
            result = _run_wake_hook({"session_id": "resumed-as"}, env)

        self.assertEqual(result.returncode, ghark.wake.WAKE)
        self.assertIn("owner/repo#12", result.stderr)

    def test_hook_without_a_usable_session_exits_quietly(self) -> None:
        env = {k: v for k, v in self.env.items() if k != "CLAUDE_CODE_SESSION_ID"}

        result = _run_wake_hook({"session_id": "../escape"}, env)

        self.assertEqual(result.returncode, ghark.wake.QUIET)
        self.assertEqual(result.stderr, "")
        self.assertFalse(ghark.wake.ghark_state_dir().exists())


def _event(
    *,
    command: str = "gh pr create --fill",
    stdout: str = f"{PR_URL}\n",
    interrupted: bool = False,
) -> dict[str, Any]:
    return {
        "session_id": "session",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp",
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "Open a PR"},
        "tool_response": {
            "stdout": stdout,
            "stderr": "",
            "interrupted": interrupted,
            "isImage": False,
        },
    }


def _run_main(stdin: str) -> str:
    stdout = io.StringIO()
    with (
        mock.patch("sys.stdin", io.StringIO(stdin)),
        mock.patch("sys.stdout", stdout),
    ):
        ghark.hooks.subscribe_hook()
    return stdout.getvalue()


def _isolated_state(test: unittest.TestCase) -> dict[str, str]:
    """Point the state directory at a temporary one for ``test``; return the env."""
    directory = test.enterContext(tempfile.TemporaryDirectory())
    env = dict(os.environ, XDG_STATE_HOME=directory)
    test.enterContext(mock.patch.dict(os.environ, env))
    return env


def _run_wake_hook(
    event: dict[str, Any], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "import ghark.wake; ghark.wake.wake_hook()"],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _pr(number: int) -> ghark.models.PullRequestRef:
    return ghark.models.PullRequestRef("owner", "repo", number)


def _never() -> float:
    return time.monotonic() + 3600


if __name__ == "__main__":
    unittest.main()
