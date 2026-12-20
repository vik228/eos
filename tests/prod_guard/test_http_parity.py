"""Local engine regressions; command strings are never executed."""
from test_prod_guard import GuardTestCase


class HttpParity(GuardTestCase):
    def test_writes(self):
        for command in (
            "curl http://clickhouse.example.internal:8123 --data 'DROP TABLE t'",
            "wget 'https://clickhouse.example.internal:8443/?query=DROP%20TABLE%20t'",
            "http POST http://db.prod.acme.test query='DELETE FROM t'",
            "python3 -c \"import requests; requests.post('http://clickhouse.example.internal:8123', data='DROP TABLE t')\"",
            "curl http://db.prod.acme.test --data @payload.sql",
            "curl http://db.prod.acme.test --data '$BODY'",
        ):
            with self.subTest(command=command):
                self.assertNeedsApproval(command)

    def test_reads_and_nonprod(self):
        for command in (
            "curl http://clickhouse.example.internal:8123 --data 'SELECT 1'",
            "curl http://db.prod.acme.test --data 'SELECT 1'",
            "curl http://development.example.internal --data 'DROP TABLE t'",
            "python3 -c \"import requests; requests.post('http://db.prod.acme.test', data='SELECT 1')\"",
        ):
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_profiles(self):
        for prog in ('kubectl --context development get pods', 'helm list', 'terraform version',
                     'eksctl get cluster', 'cat notes.txt', 'pwd', 'head notes.txt', './script.sh'):
            for prefix in ('AWS_PROFILE=acme-admin ', 'env AWS_DEFAULT_PROFILE=acme-admin '):
                with self.subTest(prog=prog, prefix=prefix):
                    self.assertNeedsApproval(prefix + prog)

    def test_configure(self):
        for op in ('list', 'get region', 'get output'):
            self.assertAllowed('aws configure ' + op + ' --profile acme-admin')
        for op in ('export-credentials', 'get aws_secret_access_key', 'get aws_access_key_id',
                   'get credential_process', 'set region example'):
            self.assertNeedsApproval('aws configure ' + op + ' --profile acme-admin')
