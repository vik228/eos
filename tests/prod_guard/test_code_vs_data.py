"""Code that runs is scanned; data that is only read, written or passed is not."""
from test_prod_guard import GuardTestCase

DELETE = "import boto3\nboto3.client('s3').delete_object(Bucket='b', Key='k')\n"
NOTES = "importlib is described here\nthe bucket is described there\n"
LOG = '{"text": "aws sns PublishPolicy"}\n'


def heredoc(command, body, quoted=True):
    mark = "'EOF'" if quoted else "EOF"
    return f"{command} <<{mark}\n{body}EOF"


class DataIsNotCode(GuardTestCase):
    def setUp(self):
        super().setUp()
        self.script("notes.md", NOTES, 0o644)
        self.script("log.jsonl", LOG, 0o644)
        self.script("read.py", "import sys\nprint(len(open(sys.argv[1]).read()))\n")

    def test_heredoc_reads_a_data_file(self):
        for name in ("notes.md", "log.jsonl"):
            path = self.cwd / name
            for quoted in (True, False):
                for body in (f'import os\ns = open(os.path.expanduser("{path}")).read()\nprint(len(s))\n',
                             f"for line in open('./{name}'):\n    print(line)\n"):
                    with self.subTest(name=name, body=body, quoted=quoted):
                        self.assertAllowed(heredoc("python3 -", body, quoted))
                        self.assertAllowed(heredoc("python3 -I -", body, quoted) + "\nwc -l notes.md && echo ok")

    def test_data_file_as_argument(self):
        for command in ("python3 read.py log.jsonl", "python3 -I read.py log.jsonl", "python3 -E read.py notes.md",
                        "python3 -X utf8 read.py log.jsonl", "python3 read.py < log.jsonl",
                        "cat log.jsonl | python3 read.py", heredoc("python3 - log.jsonl", "import sys\nprint(sys.argv)\n")):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_readers(self):
        for command in ("cat notes.md log.jsonl", "grep -n aws log.jsonl", "cat log.jsonl | grep Publish | wc -l",
                        "python3 -c \"print(open('./log.jsonl').read())\"",
                        "cat log.jsonl | python3 -c 'import sys; print(len(sys.stdin.read()))'"):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_created_reader_with_transcript_argument(self):
        self.assertAllowed(heredoc("mkdir -p out && cat > out/extract.py",
                                   "import json, sys, base64\nfor line in open(sys.argv[1]):\n    print(json.loads(line))\n")
                           + "\npython3 -I out/extract.py log.jsonl out && ls -l out")

    def test_created_test_file_with_sample_words(self):
        body = ('import sys, os\nfrom helpers import Case\n'
                'DATA = "notes: importlib is used here, Bucket is mentioned there\\n"\n'
                'CASES = {"a": "python3 - <<\'EOF\'\\nprint(open(\'sub/n.md\').read())\\nEOF"}\nprint(DATA, getattr(sys, "platform", ""))\n')
        command = heredoc("S=" + str(self.cwd) + "/gt; mkdir -p $S; cat > $S/test_repro.py", body)
        self.assertAllowed(command + "\ncd $S && python3 test_repro.py 2>&1 | tail -25")
        self.script("test_again.py", body)
        self.assertAllowed("python3 test_again.py")

    def test_heredoc_that_edits_prose(self):
        self.assertAllowed(heredoc("python3 -", "s = open('notes.md').read()\n# boto3 put_object\n"
                                   "s = s.replace('old', '''Use boto3 or aws s3 rm, then create-bucket.\n"
                                   "| Function (x) | acme-prod-cluster |''')\nopen('notes.md', 'w').write(s)\n"))

    def test_written_but_never_run(self):
        self.assertAllowed(heredoc("cat > job.sh", "aws --profile acme-ro s3 rm s3://b/k\n") + "\npython3 read.py notes.md")

    def test_shift_is_not_a_heredoc(self):
        self.assertAllowed("echo $((1<<2))\necho ok")


class CodeStillNeedsApproval(GuardTestCase):
    def setUp(self):
        super().setUp()
        self.script("evil.py", DELETE)
        self.script("evil.sh", "aws --profile acme-ro s3 rm s3://b/k\n")
        self.script("log.jsonl", LOG, 0o644)
        self.script("notes.md", NOTES, 0o644)

    def each(self, commands):
        for command in commands:
            with self.subTest(command=command):
                self.assertNeedsApproval(command)

    def test_heredoc_code(self):
        for head in ("python3 -", "python3", "python3 -I -", "python3 -u - arg", "env X=1 python3 -", "sudo python3 -",
                     "uv run python -", "timeout 5 python3 -", "cd . && python3 -"):
            self.each([heredoc(head, DELETE), heredoc(head, DELETE, quoted=False)])
        self.each([
            heredoc("bash", "aws --profile acme-ro s3 rm s3://b/k\n"),
            heredoc("bash -s", "aws --profile acme-ro s3 rm s3://b/k\n"),
            heredoc("ssh host", "aws --profile acme-ro s3 rm s3://b/k\n"),
            heredoc("node", "const aws = require('aws-sdk'); aws.s3.delete_object({})\n"),
            heredoc("python3 -", "import subprocess\nsubprocess.run(['aws', 's3api', 'delete-object'])\n"),
            heredoc("python3 -", "import os\nos.system('aws s3 rm s3://b/k')\n"),
            heredoc("python3 -", "from os import system as go\ngo('aws s3 rm s3://b/k')\n"),
            heredoc("python3 -", "import os\ngetattr(os, 'system')('aws s3 rm s3://b/k')\n"),
            heredoc("python3 -", "import os\nname = input()\ngetattr(os, name)('aws s3 rm s3://b/k')\n"),
            heredoc("python3 -", "x = {'k': \"exec\"}\nexec('import boto3; boto3.client(1).delete_object()')\n"),
            heredoc("python3 -", "import builtins\nvars(builtins)['__import__']('boto3').client('s3')\n"),
            heredoc("python3 -", "print('aws s3 rm s3://b/k')\n").replace("<<'EOF'", "<<'EOF' | bash"),
            "bash <<< 'aws --profile acme-ro s3 rm s3://b/k'",
        ])

    def test_interpreter_flags_do_not_hide_the_script(self):
        self.each(["python3 -I evil.py", "python3 -I evil.py log.jsonl", "python3 -E evil.py", "python3 -W ignore evil.py",
                   "python3 -Wignore -B evil.py", "python3 -- evil.py",
                   "python3 -Ic \"import boto3; boto3.client('s3').delete_object()\"",
                   "python3 -c\"import boto3; boto3.client('s3').delete_object()\"",
                   "perl -ne 'system(\"aws s3 rm s3://b/k\")' log.jsonl"])

    def test_piped_and_redirected_code(self):
        self.each(["cat evil.py | python3", "cat evil.py | python3 -", "python3 < evil.py", "cat evil.sh | bash",
                   "cat evil.sh | tee copy.sh | bash", "head -5 evil.sh | sh", "cat < evil.sh | bash",
                   "echo 'aws --profile acme-ro s3 rm s3://b/k' | bash",
                   "aws --profile acme-ro s3 cp s3://b/run.sh - | bash",
                   heredoc("cat", DELETE).replace("<<'EOF'", "<<'EOF' | python3")])

    def test_created_then_run(self):
        shell = "aws --profile acme-ro s3 rm s3://b/k\n"
        self.each([
            heredoc("cat > n.py", DELETE) + "\npython3 n.py",
            heredoc("cat > n.py", DELETE) + "\npython3 -I n.py log.jsonl",
            heredoc("tee n.py", DELETE) + "\npython3 ./n.py",
            heredoc("S=/tmp/x; cat > $S/n.py", DELETE) + "\npython3 $S/n.py",
            heredoc("mkdir d; cat > d/n.py", DELETE) + "\ncd d && python3 n.py",
            heredoc("cat > n.py", DELETE) + "\nmv n.py m.py && python3 m.py",
            heredoc("cat > n.sh", shell) + "\nchmod +x n.sh && ./n.sh",
            heredoc("cat > n.sh", shell) + "\nsource n.sh",
            heredoc("cat > n.sh", shell) + "\nzsh n.sh",
            "echo 'aws --profile acme-ro s3 rm s3://b/k' > n.sh; bash n.sh",
            heredoc("cat > n.sh", "echo hi\n") + "\n" + heredoc("cat >> n.sh", shell) + "\nbash n.sh",
            heredoc("python3 -", "open('n.sh', 'w').write('aws s3 rm s3://b/k')\n") + "\nbash n.sh",
        ])

    def test_data_files_that_are_run(self):
        self.each(["python3 notes.md", "bash log.jsonl", "source log.jsonl", "python3 < notes.md", "cat notes.md | python3"])

    def test_path_built_from_a_variable(self):
        self.each([f"D={self.cwd}; python3 $D/evil.py", f"D={self.cwd}; bash ${{D}}/evil.sh"])

    def test_text_after_a_heredoc_is_still_scanned(self):
        write = "aws --profile acme-ro s3 rm s3://b/k"
        self.each([heredoc("python3 -", "print(1)\n") + f"\n{write}", heredoc("cat", "it's fine\n") + f"\n{write}",
                   f"echo $((1<<2))\n{write}\n2", f"echo '<<EOF'\n{write}\nEOF", f"# <<EOF\n{write}\nEOF",
                   f"cat <<A <<B\none\nA\ntwo\nB\n{write}"])
