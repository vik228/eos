"""AWS CLI argv parsing and read-only operation classification.

Global flags may appear anywhere in the argv. The operation is classified with
an explicit read-only allowlist; anything unknown or unparseable is "unknown",
which the guard treats as a write. Calls that hand out credentials (export,
session tokens, role assumption, reading secret keys from the config) are
"mint": they need approval on admin or unlisted profiles, because they would
put that profile's power into the agent's context.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

GLOBAL_VALUE_FLAGS = {
    "--profile", "--region", "--output", "--endpoint-url", "--query", "--ca-bundle",
    "--cli-read-timeout", "--cli-connect-timeout", "--color", "--cli-binary-format",
}
GLOBAL_BOOL_FLAGS = {
    "--debug", "--no-verify-ssl", "--no-paginate", "--no-sign-request", "--no-cli-pager",
    "--cli-auto-prompt", "--no-cli-auto-prompt",
}
# Credential and local CLI setup; never touches account resources. Minting
# subcommands below are checked first.
LOCAL_SERVICES = {"sso", "login", "configure", "help"}
MINT_PAIRS = {
    ("configure", "export-credentials"), ("sts", "get-session-token"), ("sts", "get-federation-token"),
    ("sts", "assume-role"), ("sts", "assume-role-with-saml"), ("sts", "assume-role-with-web-identity"),
    ("sts", "assume-root"), ("sso", "get-role-credentials"),
}
# Minting that does not depend on the selected profile (the role is an argument).
MINT_ALWAYS = {("sso", "get-role-credentials")}
SECRET_CONFIG_KEY_RE = re.compile(r"(secret|session_token|security_token|access_key)", re.I)

READ_PREFIXES = (
    "get-", "list-", "describe-", "head-", "batch-get-", "lookup-", "search-", "filter-",
    "simulate-", "validate-", "estimate-", "decode-",
)
READ_EXACT = {"query", "scan", "wait", "help", "select-object-content"}
READ_PAIRS = {
    ("logs", "tail"), ("logs", "start-query"), ("logs", "stop-query"), ("logs", "start-live-tail"),
    ("eks", "update-kubeconfig"), ("iam", "generate-credential-report"),
    ("iam", "generate-service-last-accessed-details"),
}

S3_VALUE_FLAGS = {
    "--exclude", "--include", "--acl", "--storage-class", "--content-type", "--cache-control",
    "--content-disposition", "--content-encoding", "--content-language", "--expires", "--sse",
    "--sse-kms-key-id", "--sse-c", "--sse-c-key", "--sse-c-copy-source", "--sse-c-copy-source-key",
    "--grants", "--metadata", "--metadata-directive", "--website-redirect", "--page-size",
    "--source-region", "--expected-size", "--request-payer", "--checksum-algorithm",
    "--checksum-mode", "--copy-props",
}
S3_BOOL_FLAGS = {
    "--recursive", "--dryrun", "--quiet", "--only-show-errors", "--no-progress",
    "--follow-symlinks", "--no-follow-symlinks", "--no-guess-mime-type", "--delete",
    "--exact-timestamps", "--size-only", "--force-glacier-transfer", "--ignore-glacier-warnings",
    "--human-readable", "--summarize",
}

MISSING = object()


@dataclass
class AwsCall:
    kind: str  # local | read | mint | write | unknown
    desc: str
    profile: object = MISSING  # raw --profile value, or MISSING


def is_mint_operation(service: str, operation: str) -> bool:
    return (service.lower(), operation.lower()) in MINT_PAIRS


def is_read_operation(service: str, operation: str) -> bool:
    op = operation.lower()
    if is_mint_operation(service, op):
        return False
    return op in READ_EXACT or op.startswith(READ_PREFIXES) or (service.lower(), op) in READ_PAIRS


def api_to_cli(operation: str) -> str:
    """ListObjectsV2 / list_objects_v2 -> list-objects-v2."""
    if "_" in operation or operation.islower():
        return operation.replace("_", "-").lower()
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", operation).lower()


def _classify_s3(op: str, rest: list) -> tuple:
    if op == "ls":
        return "read", "s3 ls"
    if op not in ("cp", "sync"):
        return "write", f"s3 {op}"
    positionals = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        flag = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if flag in S3_VALUE_FLAGS:
            i += 1 if "=" in arg else 2
            continue
        if flag in S3_BOOL_FLAGS:
            i += 1
            continue
        if arg.startswith("-") and arg != "-":
            return "unknown", f"s3 {op} with unrecognized option {arg}"
        positionals.append(arg)
        i += 1
    if len(positionals) != 2:
        return "unknown", f"s3 {op} without exactly one source and one destination"
    src, dst = positionals
    if "$" in dst or "`" in dst:
        return "unknown", f"s3 {op} to an unresolved destination"
    if dst.startswith(("s3://", "arn:")):
        return "write", f"s3 {op} to S3"
    return "read", f"s3 {op} to a local destination"


def parse_aws(args: list) -> AwsCall:
    profile: object = MISSING
    positionals: list = []
    rest: list = []
    i = 0
    while i < len(args):
        arg = args[i]
        flag, value = (arg.split("=", 1) + [None])[:2] if arg.startswith("--") else (arg, None)
        if flag in GLOBAL_VALUE_FLAGS:
            if value is None:
                if i + 1 >= len(args):
                    return AwsCall("unknown", f"missing value for {flag}", profile)
                value = args[i + 1]
                i += 1
            if flag == "--profile":
                profile = value
            i += 1
            continue
        if flag in GLOBAL_BOOL_FLAGS:
            i += 1
            continue
        if len(positionals) < 2:
            if arg == "--version" and not positionals:
                return AwsCall("local", "--version", profile)
            if arg.startswith("-"):
                return AwsCall("unknown", f"unrecognized option {arg} before the operation", profile)
            positionals.append(arg)
        else:
            rest.append(arg)
        i += 1
    if not positionals:
        return AwsCall("unknown", "no service", profile)
    service = positionals[0]
    op = positionals[1] if len(positionals) > 1 else ""
    if is_mint_operation(service, op):
        kind = "mint_always" if (service, op) in MINT_ALWAYS else "mint"
        return AwsCall(kind, f"{service} {op}", profile)
    if service == "configure" and op == "get" and any(SECRET_CONFIG_KEY_RE.search(a) for a in rest):
        return AwsCall("mint", "configure get of a secret key", profile)
    if service == "configure":
        if op == "list" or (op == "get" and rest in (["region"], ["output"])):
            return AwsCall("local", f"configure {op}", profile)
        return AwsCall("unknown", f"configure {op}", profile)
    if service in LOCAL_SERVICES:
        return AwsCall("local", service, profile)
    if len(positionals) < 2:
        return AwsCall("unknown", f"{service} without an operation", profile)
    op = positionals[1]
    if op == "help":
        return AwsCall("local", f"{service} help", profile)
    if service == "s3":
        kind, desc = _classify_s3(op, rest)
        return AwsCall(kind, desc, profile)
    kind = "read" if is_read_operation(service, op) else "write"
    return AwsCall(kind, f"{service} {op}", profile)


def boto3_call_is_read(service: Optional[str], operation: Optional[str]) -> bool:
    if not service or not operation:
        return False
    return is_read_operation(service, api_to_cli(operation))
