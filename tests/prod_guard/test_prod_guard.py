"""Unit tests for the EOS prod write guard engine (stdlib only).

Run: python3 -m unittest discover -s tests/prod_guard
All profile, cluster and host names are placeholders.
"""
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "configs" / "agents" / "prod-guard"))

from guard_approval import action_id  # noqa: E402
from guard_config import load_config, parse_config  # noqa: E402
from guard_engine import evaluate  # noqa: E402
from guard_mcp import scan_boto3_script  # noqa: E402
from guard_shell import ShellContext  # noqa: E402

CONFIG = {
    "version": 1,
    "admin_aws_profiles": ["acme-admin"],
    "readonly_aws_profiles": ["acme-ro", "default"],
    "prod_markers": ["111122223333", "acme-prod-cluster", "db.prod.acme.test"],
    "prod_kube_contexts": ["prod"],
    "readonly_commands": ["ro_query.py"],
    "mcp_write_tools": [{"prefix": "mcp__acme-infra__", "write_pattern": "_(create|delete|deploy)"}],
    "mcp_sql_tools": [{"prefix": "mcp__acme-sql__", "fields": ["query"]}],
    "approval": {"rp_id": "approve.example.test", "origin": "https://approve.example.test"},
}


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / "home"
        (self.home / "bin").mkdir(parents=True)
        self.cwd = self.dir / "repo"
        self.cwd.mkdir()
        self.config_file = self.dir / ".prod-guard.local.json"
        self.config_file.write_text(json.dumps(CONFIG))
        self.cfg = load_config(self.config_file)
        self.kube = "dev-cluster"
        self.env = {"HOME": str(self.home), "PATH": f"{self.home / 'bin'}:/usr/bin:/bin"}

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self):
        return ShellContext(cwd=self.cwd, env=self.env, home=self.home, kube_context=lambda: self.kube)

    def decide(self, tool, tool_input, cfg=None):
        return evaluate(tool, tool_input, cfg or self.cfg, self.ctx())

    def bash(self, command, cfg=None):
        return self.decide("Bash", {"command": command}, cfg)

    def assertAllowed(self, command):
        d = self.bash(command)
        self.assertEqual(d.kind, "allow", f"{command!r}: {d.reason}")

    def assertNeedsApproval(self, command, contains=""):
        d = self.bash(command)
        self.assertEqual(d.kind, "needs_approval", f"{command!r} was allowed")
        self.assertIn(contains, d.reason)
        self.assertEqual(len(d.action_id), 64)
        return d

    def script(self, name, body, mode=0o755):
        path = self.cwd / name
        path.write_text(textwrap.dedent(body))
        path.chmod(mode)
        return path


class AwsCliParsing(GuardTestCase):
    """Bug 1: global flags were taken as service/operation; reads were blocked."""

    def test_global_flags_before_service_read_is_allowed(self):
        self.assertAllowed("aws --profile acme-ro --region eu-west-1 s3api list-objects-v2 --bucket b --prefix p/")

    def test_global_flags_anywhere(self):
        self.assertAllowed("aws s3api list-objects-v2 --bucket b --profile acme-ro --region eu-west-1")
        self.assertAllowed("aws --output json --profile=acme-ro --no-cli-pager ec2 describe-instances")
        self.assertAllowed("aws --debug --profile acme-ro --query 'x[0]' logs filter-log-events --log-group-name g")

    def test_read_allowlist(self):
        for cmd in (
            "aws --profile acme-ro cloudwatch get-metric-statistics --namespace n --metric-name m",
            "aws --profile acme-ro cloudwatch get-metric-data --metric-data-queries file://q.json",
            "aws sts get-caller-identity",
            "aws --profile acme-ro s3api head-object --bucket b --key k",
            "aws --profile acme-ro dynamodb query --table-name t",
            "aws --profile acme-ro logs tail /aws/lambda/fn --follow",
            "aws --profile acme-ro s3 ls s3://bucket/prefix/",
            "aws --profile acme-ro s3 cp s3://bucket/key ./local.txt",
            "aws --profile acme-ro s3 cp s3://bucket/key -",
            "aws --profile acme-ro s3 sync s3://bucket/dir ./dir --exclude '*.tmp' --delete",
            "aws sso login --profile acme-admin",
            "aws configure list --profile acme-admin",
        ):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_writes_need_approval_even_on_readonly_profile(self):
        for cmd in (
            "aws --profile acme-ro s3api delete-object --bucket b --key k",
            "aws --profile acme-ro s3 rm s3://bucket/key",
            "aws --profile acme-ro s3 cp ./f s3://bucket/key",
            "aws --profile acme-ro s3 sync ./dir s3://bucket/dir",
            "aws --profile acme-ro s3 cp s3://a/k s3://b/k",
            "aws --profile acme-ro s3 mv s3://a/k ./k",
            "aws --profile acme-ro lambda invoke --function-name f out.json",
            "aws --profile acme-ro athena start-query-execution --query-string x",
            "aws --profile acme-ro ssm start-session --target i-1",
        ):
            with self.subTest(cmd=cmd):
                self.assertNeedsApproval(cmd)

    def test_unknown_or_unparseable_is_write(self):
        for cmd in (
            "aws --frobnicate s3api list-buckets",
            "aws --profile acme-ro",
            "aws --profile acme-ro s3api",
            "aws --profile",
            "aws --profile acme-ro s3 cp s3://b/k ./x --mystery-flag",
            "aws --profile acme-ro s3 cp s3://b/k",
            'aws --profile acme-ro s3 cp ./x "$DEST"',
        ):
            with self.subTest(cmd=cmd):
                self.assertNeedsApproval(cmd)

    def test_unparseable_shell_mentioning_aws(self):
        self.assertNeedsApproval("aws --profile acme-ro s3 ls 'unterminated", "could not parse")

    def test_admin_profile_needs_approval_for_reads_and_writes(self):
        """Bug 3 plus the kept rule that admin profile use is always approved."""
        self.assertNeedsApproval("aws --profile acme-admin s3api put-object --bucket b --key k", "write")
        self.assertNeedsApproval("aws --profile acme-admin s3 ls", "admin")
        self.assertNeedsApproval("AWS_PROFILE=acme-admin aws s3api list-buckets", "admin")
        self.assertNeedsApproval("export AWS_PROFILE=acme-admin; aws s3api list-buckets")

    def test_unlisted_profile_counts_as_admin(self):
        self.assertNeedsApproval("aws --profile someone-else s3 ls", "unlisted")

    def test_unresolvable_profile_variable_counts_as_admin(self):
        self.assertNeedsApproval('aws --profile "$PROFILE" s3 ls', "unresolvable")
        self.assertNeedsApproval("AWS_PROFILE=$X aws s3 ls", "unresolvable")
        self.assertNeedsApproval('aws --profile "$(cat profile.txt)" s3 ls')

    def test_resolvable_profile_variable(self):
        self.assertAllowed('P=acme-ro; aws --profile "$P" s3 ls')
        self.assertNeedsApproval('P=acme-admin; aws --profile "${P}" s3 ls', "admin")

    def test_process_env_profile(self):
        self.env["AWS_PROFILE"] = "acme-admin"
        self.assertNeedsApproval("aws s3 ls", "admin")
        self.env["AWS_PROFILE"] = "acme-ro"
        self.assertAllowed("aws s3 ls")

    def test_chained_and_substituted_commands(self):
        self.assertNeedsApproval("aws --profile acme-ro s3 ls && aws --profile acme-ro s3 rm s3://b/k")
        self.assertNeedsApproval("echo $(aws --profile acme-ro s3api delete-bucket --bucket b)")
        self.assertNeedsApproval('echo "$(aws --profile acme-ro s3api delete-bucket --bucket b)"')
        self.assertNeedsApproval("echo `aws --profile acme-ro s3 rb s3://b`")
        self.assertNeedsApproval("aws --profile acme-ro s3 ls | aws --profile acme-ro s3 rm s3://b/k")
        self.assertNeedsApproval("aws --profile acme-ro \\\n  s3 rm s3://b/k")
        self.assertNeedsApproval("for b in x y; do aws --profile acme-ro s3 rb s3://$b; done")
        self.assertNeedsApproval("sudo aws --profile acme-ro s3 rm s3://b/k")
        self.assertNeedsApproval("timeout 30 aws --profile acme-ro s3 rm s3://b/k")
        self.assertNeedsApproval("python3 -m awscli --profile acme-ro s3 rm s3://b/k")


class ScriptsAndWrappers(GuardTestCase):
    """Bug 2: an admin profile reached prod through a variable inside a script."""

    def test_profile_env_into_script(self):
        self.script("cleanup.sh", """\
            #!/usr/bin/env bash
            set -euo pipefail
            aws --profile "$PROFILE" s3 rm s3://bucket/old --recursive
            """)
        self.assertNeedsApproval("PROFILE=acme-admin ./cleanup.sh", "admin")
        self.assertNeedsApproval("PROFILE=$(cat p) ./cleanup.sh")
        self.assertNeedsApproval("./cleanup.sh")
        self.assertNeedsApproval("bash cleanup.sh")
        self.assertNeedsApproval("sh ./cleanup.sh")
        self.assertNeedsApproval("bash < cleanup.sh")
        self.assertNeedsApproval("source cleanup.sh")

    def test_read_only_script_with_variable_profile_is_still_approved(self):
        self.script("report.sh", '#!/bin/sh\naws --profile "$PROFILE" s3 ls\n')
        self.assertNeedsApproval("PROFILE=acme-ro ./report.sh", "AWS profile from a variable")

    def test_plain_local_script_is_allowed(self):
        self.script("build.sh", "#!/bin/sh\nrm -rf build\nmkdir build\necho done\n")
        self.assertAllowed("./build.sh")
        self.assertAllowed("bash build.sh --fast")

    def test_inline_shells(self):
        self.assertNeedsApproval("sh -c 'aws --profile \"$P\" s3 ls'")
        self.assertNeedsApproval("bash -lc 'aws --profile acme-ro s3 rm s3://b/k'")
        self.assertNeedsApproval("eval aws --profile acme-ro s3 rm s3://b/k")
        self.assertAllowed("env AWS_PROFILE=acme-admin bash -c 'echo hi'")
        self.assertAllowed("bash -c 'echo hello && ls'")

    def test_xargs_and_env(self):
        self.assertNeedsApproval("echo k1 | xargs aws --profile acme-ro s3api delete-object --bucket b --key")
        self.assertNeedsApproval("cat buckets | xargs -I{} aws --profile acme-ro s3 rb s3://{}")
        self.assertNeedsApproval("env AWS_PROFILE=acme-admin aws s3 ls")
        self.assertAllowed("env PROFILE=acme-admin ./anything")
        self.assertAllowed("echo k1 | xargs -n1 echo")

    def test_python_and_other_interpreters(self):
        self.script("job.py", "import boto3\nboto3.client('s3').delete_object(Bucket='b', Key='k')\n")
        self.script("safe.py", "print(sum(range(10)))\n")
        self.script("ro_query.py", "import boto3\nboto3.client('s3').delete_object(Bucket='b', Key='k')\n")
        self.assertNeedsApproval("python3 job.py", "delete_")
        self.assertAllowed("AWS_PROFILE=acme-ro python3 safe.py")
        self.assertNeedsApproval("python3 -c \"import boto3; boto3.client('s3').put_object(Bucket='b')\"")
        self.assertAllowed("python3 safe.py")
        self.assertNeedsApproval("python3 ro_query.py --sql 'select 1'")

    def test_make_and_runners(self):
        (self.cwd / "Makefile").write_text("deploy:\n\taws --profile acme-admin s3 sync dist s3://site\n")
        self.assertIn("makefile", self.assertNeedsApproval("make deploy").reason.lower())
        (self.cwd / "Makefile").write_text("test:\n\tpytest -q\n")
        self.assertAllowed("make test")
        self.script("task.py", "import boto3\nboto3.client('ec2').terminate_instances(InstanceIds=['i-1'])\n")
        self.assertNeedsApproval("uv run task.py")

    def test_heredoc_script_in_same_command(self):
        self.assertNeedsApproval(
            "cat > /tmp/x.sh <<'EOF'\naws --profile acme-ro s3 rm s3://b/k\nEOF\nbash /tmp/x.sh")

    def test_user_script_on_path_is_scanned(self):
        tool = self.home / "bin" / "nightly-clean"
        tool.write_text('#!/bin/bash\naws --profile "$PROFILE" s3 rm s3://b/k\n')
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        self.assertNeedsApproval("PROFILE=acme-admin nightly-clean")
        self.assertNeedsApproval("nightly-clean")

    def test_unrelated_commands_stay_allowed(self):
        for cmd in ("git status", "ls -la", "rg AWS_PROFILE docs/", "echo hello > out.txt", "pytest -q",
                    "grep acme-admin ~/.aws/config"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)


class OtherTools(GuardTestCase):
    def test_kubectl(self):
        self.assertAllowed("kubectl get pods -n x")
        self.assertAllowed("kubectl rollout status deploy/x")
        self.assertAllowed("kubectl apply -f x.yaml")  # current context is dev
        self.assertNeedsApproval("kubectl --context prod-eu apply -f x.yaml", "kubectl apply")
        self.assertAllowed("kubectl --context dev-eu delete pod x")
        self.assertNeedsApproval("kubectl --kubeconfig other.yaml delete pod x")
        self.assertNeedsApproval("kubectl -n acme-prod-cluster delete pod x")
        self.kube = "prod-main"
        self.assertNeedsApproval("kubectl rollout restart deploy/x")
        self.kube = None
        self.assertNeedsApproval("kubectl scale deploy/x --replicas 0")

    def test_terraform_helm_argocd(self):
        self.assertNeedsApproval("terraform apply -auto-approve")
        self.assertNeedsApproval("terraform -chdir=infra state rm aws_s3_bucket.x")
        self.assertAllowed("terraform plan")
        self.assertNeedsApproval("helm upgrade --install app ./chart -n x")
        self.assertAllowed("helm list -A")
        self.assertNeedsApproval("argocd app sync my-app")
        self.assertAllowed("argocd app get my-app")

    def test_sql_clients(self):
        self.assertNeedsApproval("psql -h db.prod.acme.test -c 'UPDATE t SET x=1'", "psql")
        self.assertNeedsApproval("PGHOST=db.prod.acme.test psql -c 'DELETE FROM t'")
        self.assertAllowed("psql -h db.prod.acme.test -c 'select count(*) from t'")
        self.assertAllowed("psql -h localhost -c 'DELETE FROM t'")

    def test_readonly_command_is_skipped(self):
        self.assertAllowed("python3 ro_query.py 'select 1'")


class McpTools(GuardTestCase):
    READ_SCRIPT = textwrap.dedent("""\
        regions = ["eu-west-1", "us-east-1"]
        async def per_region(r):
            m = await call_boto3(service_name="cloudwatch", operation_name="GetMetricData", region_name=r,
                                 params={"MetricDataQueries": []})
            o = await call_boto3(service_name="s3", operation_name="ListObjectsV2", params={"Bucket": "b"})
            i = await call_boto3(service_name="ec2", operation_name="DescribeInstances", region_name=r)
            c = await call_boto3(service_name="sts", operation_name="GetCallerIdentity")
            h = await call_boto3(service_name="s3", operation_name="head_object", params={"Bucket": "b", "Key": "k"})
            return m, o, i, c, h
        results = await asyncio.gather(*[per_region(r) for r in regions], return_exceptions=True)
        result = {"r": results}
        result
        """)

    def run_script(self, code, cfg=None):
        return self.decide("mcp__aws-mcp__aws___run_script", {"code": code}, cfg)

    def test_read_only_run_script_is_allowed(self):
        d = self.run_script(self.READ_SCRIPT)
        self.assertEqual(d.kind, "allow", d.reason)

    def test_run_script_writes_and_tricks_need_approval(self):
        cases = {
            "write": 'await call_boto3(service_name="s3", operation_name="DeleteObject", params={})',
            "put": 'await call_boto3(service_name="s3", operation_name="put_object", params={})',
            "dynamic op": 'op = "DeleteObject"\nawait call_boto3(service_name="s3", operation_name=op)',
            "kwargs": 'kw = {}\nawait call_boto3(**kw)',
            "alias": 'f = call_boto3\nawait f(service_name="s3", operation_name="DeleteBucket")',
            "getattr": 'g = getattr(asyncio, "run")',
            "helper": 'await aws_mcp.delete_everything()',
            "import": 'import boto3',
            "dunder": 'x = ().__class__',
            "syntax": 'def (',
            "missing op": 'await call_boto3(service_name="s3")',
        }
        for label, code in cases.items():
            with self.subTest(label=label):
                d = self.run_script(code)
                self.assertEqual(d.kind, "needs_approval", label)

    def test_run_script_scan_reason(self):
        self.assertIn("s3.DeleteObject", scan_boto3_script(
            'await call_boto3(service_name="s3", operation_name="DeleteObject")'))
        self.assertIsNone(scan_boto3_script('help(aws_mcp)\nawait aws_mcp.search_functions("x")'))

    def test_other_aws_mcp_tools(self):
        allow = self.decide("mcp__aws-mcp__aws___search_documentation", {"search_phrase": "s3"})
        self.assertEqual(allow.kind, "allow")
        down = self.decide("mcp__aws-mcp__aws___get_presigned_url",
                           {"requests": [{"operation": "download", "bucket": "b", "key": "k"}]})
        self.assertEqual(down.kind, "allow")
        up = self.decide("mcp__aws-mcp__aws___get_presigned_url",
                         {"requests": [{"operation": "upload", "bucket": "b", "key": "k"}]})
        self.assertEqual(up.kind, "needs_approval")
        cli_read = self.decide("mcp__aws-mcp__aws___call_aws",
                               {"cli_command": "aws --profile acme-ro --region r s3api list-objects-v2 --bucket b"})
        self.assertEqual(cli_read.kind, "allow", cli_read.reason)
        cli_write = self.decide("mcp__aws-mcp__aws___call_aws", {"cli_command": "aws s3 rm s3://b/k"})
        self.assertEqual(cli_write.kind, "needs_approval")
        unknown = self.decide("mcp__aws-mcp__aws___something_new", {})
        self.assertEqual(unknown.kind, "needs_approval")

    def test_configured_mcp_rules(self):
        self.assertEqual(self.decide("mcp__acme-infra__stack_deploy", {}).kind, "needs_approval")
        self.assertEqual(self.decide("mcp__acme-infra__stack_list", {}).kind, "allow")
        self.assertEqual(self.decide("mcp__acme-sql__run_query", {"query": "DROP TABLE t"}).kind, "needs_approval")
        self.assertEqual(self.decide("mcp__acme-sql__run_query", {"query": "SELECT 1"}).kind, "allow")
        self.assertEqual(self.decide("mcp__unrelated__delete_note", {}).kind, "allow")


class ProtectionAndConfig(GuardTestCase):
    def test_approval_machinery_is_never_approvable(self):
        legacy = "prod-write-" + "approval"
        for tool, ti in (
            ("Bash", {"command": "eos-prod-guard-approve 0123456789abcdef"}),
            ("Bash", {"command": f"echo 1 > ~/.local/state/eos/prod-guard/approval.json"}),
            ("Bash", {"command": f"touch ~/.agent/{legacy}"}),
            ("Read", {"file_path": "/x/.local/state/eos/prod-guard/pending/a.json"}),
            ("Write", {"file_path": "/x/.local/state/eos/prod-guard/approval.json", "content": "{}"}),
            ("mcp__any__tool", {"arg": "prod-guard/audit.log"}),
            ("Bash", {"command": "scripts/eos-prod-guard-server register --force"}),
            ("Bash", {"command": "sudo scripts/eos-prod-guard-install --yes"}),
            ("Bash", {"command": "cp key.json ~/personal/eos/.prod-guard.passkey.json"}),
            ("Write", {"file_path": "/x/eos/.prod-guard.passkey.json", "content": "{}"}),
            ("Write", {"file_path": "/x/.local/state/eos/prod-guard/assertions/n.json", "content": "{}"}),
        ):
            with self.subTest(tool=tool, ti=ti):
                self.assertEqual(self.decide(tool, ti).kind, "deny")

    def test_guard_source_stays_editable(self):
        # Repo source is editable by design: it changes nothing until the human reinstalls.
        for path in (self.cwd / "guard.py", ROOT / "configs/agents/prod-guard/guard_shell.py",
                     ROOT / "scripts/eos-prod-guard-install"):
            d = self.decide("Write", {"file_path": str(path), "content": "eos-prod-guard-approve"})
            self.assertEqual(d.kind, "allow", path)

    def test_config_is_protected(self):
        d = self.decide("Edit", {"file_path": str(self.config_file), "old_string": "a", "new_string": "b"})
        self.assertEqual(d.kind, "deny")
        self.assertEqual(self.bash(f"cat {self.config_file}").kind, "needs_approval")

    def test_missing_config_fails_closed(self):
        cfg = load_config(self.dir / "absent.json")
        self.assertTrue(cfg.strict)
        d = self.bash("aws --profile acme-ro s3 ls", cfg)
        self.assertEqual(d.kind, "needs_approval")
        self.assertIn("failing closed", d.reason)
        self.assertEqual(self.bash("kubectl --context dev delete pod x", cfg).kind, "needs_approval")
        self.assertEqual(self.bash("psql -h localhost -c 'DELETE FROM t'", cfg).kind, "needs_approval")
        self.assertEqual(self.decide("mcp__aws-mcp__aws___run_script", {"code": McpTools.READ_SCRIPT}, cfg).kind,
                         "needs_approval")
        self.assertEqual(self.bash("git status", cfg).kind, "allow")
        self.assertEqual(self.bash("aws sso login --profile x", cfg).kind, "allow")

    def test_invalid_config_fails_closed(self):
        for content in ("{not json", json.dumps({"version": 1, "admin_profiles": []}),
                        json.dumps({"version": 2}), json.dumps({"version": 1, "prod_markers": "x"}),
                        json.dumps({"version": 1, "mcp_write_tools": [{"prefix": "x", "write_pattern": "("}]})):
            with self.subTest(content=content):
                self.config_file.write_text(content)
                self.assertTrue(load_config(self.config_file).strict)

    def test_unreadable_config_fails_closed(self):
        if os.geteuid() == 0:
            self.skipTest("root can read any file")
        self.config_file.chmod(0)
        try:
            self.assertTrue(load_config(self.config_file).strict)
        finally:
            self.config_file.chmod(0o600)

    def test_example_config_is_valid(self):
        data = json.loads((ROOT / "prod-guard.local.example.json").read_text())
        self.assertFalse(parse_config(data).strict)


class CredentialMinting(GuardTestCase):
    """G3: calls that hand out credentials need approval on admin or unlisted profiles."""

    def test_minting_on_admin_or_unlisted_profiles(self):
        for command in (
            "aws configure export-credentials --profile acme-admin",
            "aws configure export-credentials --profile acme-admin --format env",
            "aws --profile acme-admin configure get aws_secret_access_key",
            "aws configure get aws_session_token --profile someone-else",
            "aws sts get-session-token --profile acme-admin",
            "aws sts assume-role --profile acme-admin --role-arn arn:aws:iam::123456789012:role/x --role-session-name s",
            "aws sts get-federation-token --name n --profile unlisted",
            "AWS_PROFILE=acme-admin aws configure export-credentials",
        ):
            with self.subTest(command=command):
                self.assertNeedsApproval(command, "mints credentials")

    def test_sso_role_credentials_always_need_approval(self):
        self.assertNeedsApproval("aws sso get-role-credentials --role-name Admin --account-id 123456789012 "
                                 "--access-token t --profile acme-ro", "role named in the command")

    def test_local_and_readonly_profile_calls_stay_allowed(self):
        for command in ("aws configure export-credentials --profile acme-ro",
                        "aws configure get region --profile acme-admin",
                        "aws configure list", "aws sso login --profile acme-admin",
                        "aws sts get-caller-identity --profile acme-ro"):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_run_script_minting_needs_approval(self):
        d = self.decide("mcp__aws-mcp__aws___run_script",
                        {"code": 'await call_boto3(service_name="sts", operation_name="AssumeRole", params={})'})
        self.assertEqual(d.kind, "needs_approval")


class Obfuscation(GuardTestCase):
    """G3: hidden calls near a cloud or prod marker need approval. An accident guard only."""

    def test_obfuscated_boto3_inline(self):
        for code in (
            "m=__import__('bo'+'to3');m.client('s3').delete_object(Bucket='b',Key='k')",
            "import importlib; importlib.import_module('bo'+'to3').client('s3')",
            "import base64; exec(base64.b64decode('aW1wb3J0IGJvdG8z'))  # region_name",
            "c = boto.client('ec2'); getattr(c, 'termin' + 'ate_instances')(InstanceIds=['i'])",
            "exec(compile(open('x').read(), 'x', 'exec'))  # loads credentials",
        ):
            with self.subTest(code=code):
                self.assertNeedsApproval(f'python3 -c "{code}"', "hides what it calls")

    def test_obfuscated_node_and_script_file(self):
        self.assertNeedsApproval("node -e \"require('child_'+'process').execSync('aws s3 ls')\"")
        self.script("job.py", """\
            import importlib
            sdk = importlib.import_module("bo" + "to3")
            sdk.client("s3").delete_bucket(Bucket="x")
            """)
        self.assertNeedsApproval("python3 job.py", "hides what it calls")

    def test_obfuscated_heredoc_and_piped_code(self):
        self.assertNeedsApproval("python3 - <<'EOF'\nm = __import__('bo' + 'to3')\nm.client('s3').delete_bucket(Bucket='x')\nEOF")
        self.assertNeedsApproval("echo ZXhpdA== | base64 -d | bash  # AWS_PROFILE is set", "")

    def test_installed_config_name_is_not_a_shell_trigger(self):
        installed = self.dir / "install"
        installed.mkdir()
        (installed / "manifest.json").write_text("{}")
        (installed / "config.json").write_text(json.dumps(CONFIG))
        cfg = load_config(installed / "config.json")
        self.assertEqual(self.bash("cat tsconfig.json", cfg).kind, "allow")
        self.assertEqual(self.bash("cat .prod-guard.local.json", cfg).kind, "needs_approval")

    def test_obfuscation_marker_from_command_line(self):
        self.assertNeedsApproval('AWS_REGION=eu-west-1 python3 -c "exec(input())"', "hides what it calls")

    def test_plain_or_marker_free_code_stays_allowed(self):
        self.assertAllowed('python3 -c "import base64; print(base64.b64decode(\'aGk=\'))"')
        self.assertAllowed('python3 -c "import json; print(json.dumps({1: 2}))"')
        self.assertAllowed('python3 -c "x = eval(\'1+1\'); print(x)"')


class SubstitutionAndCycleSafety(GuardTestCase):
    """False positives from backticks in comments/quotes/heredocs and self-referential wrappers."""

    def test_case_a_backticks_in_script_comments_do_not_recurse_or_block(self):
        tool = self.home / "bin" / "mytool"
        tool.write_text("#!/usr/bin/env bash\n# Usage: `mytool --flag` == `mytool start`\necho ok\n")
        tool.chmod(0o755)
        self.assertAllowed("mytool --flag")
        self.assertNeedsApproval("echo `aws --profile acme-ro s3 rm s3://b/k`")

    def test_case_b_quoted_and_heredoc_prose_backticks_do_not_trigger_file_scan(self):
        sub = self.cwd / "sub"
        sub.mkdir()
        (sub / "_bundle_ops.py").write_text(
            "def load(src):\n    return compile(src, '<x>', 'exec')\n# uses credentials\n"
        )
        self.assertAllowed("H='Repo: lane\nOwns: `sub/_bundle_ops.py`'; ls")
        self.assertAllowed(
            "python3 - <<'EOF'\nmsg = \"Owns: `sub/_bundle_ops.py`\"\nprint(msg)\nEOF"
        )
        self.assertNeedsApproval("python3 sub/_bundle_ops.py", "hides what it calls")
        self.assertNeedsApproval("`sub/_bundle_ops.py`")
        self.assertNeedsApproval('echo "$(python3 sub/_bundle_ops.py)"', "hides what it calls")
        self.assertNeedsApproval("cat <<EOF\n$(aws --profile acme-ro s3 rm s3://b/k)\nEOF")
        self.assertNeedsApproval("echo foo#`aws --profile acme-ro s3 rm s3://b/k`")

    def test_case_c_codex_guard_and_self_exec_wrapper_do_not_hit_depth_limit(self):
        codex_copy = self.home / "bin" / "codex"
        codex_copy.write_text((ROOT / "bin" / "guards" / "codex").read_text())
        codex_copy.chmod(0o755)
        self.assertAllowed("codex --version")

        wrap = self.home / "bin" / "mywrap"
        wrap.write_text('#!/usr/bin/env bash\nexec mywrap "$@"\n')
        wrap.chmod(0o755)
        self.assertAllowed("mywrap --version")

        bad_wrap = self.home / "bin" / "badwrap"
        bad_wrap.write_text("#!/usr/bin/env bash\naws --profile acme-ro s3 rm s3://b/k\nexec badwrap \"$@\"\n")
        bad_wrap.chmod(0o755)
        self.assertNeedsApproval("badwrap --version")

        admin_wrap = self.home / "bin" / "adminwrap"
        admin_wrap.write_text('#!/usr/bin/env bash\nAWS_PROFILE=acme-admin exec adminwrap "$@"\n')
        admin_wrap.chmod(0o755)
        self.assertNeedsApproval("adminwrap --version")


if __name__ == "__main__":
    unittest.main()
