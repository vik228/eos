"""Built-in never-store detectors: every category hits private matters of a person and passes work text."""

from __future__ import annotations

import pytest

from eos_kb.comms.config import FILTER_KINDS, FilterConfig
from eos_kb.comms.filter import default_hit, scrub_text, term_hit

CFG = FilterConfig(never_store=tuple(FILTER_KINDS), terms={})

POSITIVE = {
    "leave": [
        "I am on leave tomorrow",
        "I'm taking a leave next week",
        "Zorvik is out today",
        "She will be on leave till Friday",
        "He is out sick",
        "Taking a half day today, back post lunch",
        "I will take a leave of absence in March",
        "WFH due to heavy rain, ping me on call",
        "I applied for comp off for Saturday",
        "I will be back on Monday",
        "OOO till Thursday",
    ],
    "compensation": [
        "Waiting for my salary credit this month",
        "What is the CTC for the new joiner?",
        "He got a good hike in the appraisal",
        "Salary hike letter is pending with HR",
        "Annual increment is due in April",
        "Please share my payslip for March",
        "She asked for a raise",
        "Is the joining bonus part of the ESOP grant?",
        "They announced a pay cut for the leadership",
    ],
    "performance_of_person": [
        "Need to write his performance review by Friday",
        "He is on a PIP since last month",
        "Rahul is underperforming for two quarters now",
        "She is not performing as expected",
        "Share feedback on his performance before the calibration",
        "Her performance rating came as 3",
        "Put him on a performance improvement plan",
        "He is a poor performer according to the manager",
        "Got the appraisal rating today",
    ],
    "role_change_of_person": [
        "He has resigned and is serving notice",
        "Rahul submitted his resignation yesterday",
        "My last working day is 30th",
        "She is leaving the company next month",
        "He got fired last week",
        "Priya got promoted to senior engineer",
        "He is joining Google after the notice period",
        "Several people were laid off in the restructuring",
        "He was demoted from lead",
        "I got another offer from a startup",
        "Rahul is serving his notice",
    ],
    "health": [
        "I am not feeling well today",
        "My father is hospitalised since morning",
        "She has fever and will be offline",
        "He is unwell, will not join the call",
        "Doctor's appointment at 4, will be late",
        "Recovering from surgery, back next week",
        "I have a migraine, signing off",
        "Rahul is sick today",
        "Tested positive for covid, working from home",
        "Medical emergency at home",
        "Get well soon Amit",
    ],
    "family": [
        "I have a family emergency, need to leave",
        "Going home for my sister's wedding",
        "My wife is pregnant, due in June",
        "There was a death in the family",
        "Attending a funeral tomorrow",
        "My grandfather passed away last night",
        "Paternity leave starts from Monday",
        "I have a family function this weekend",
        "My son has his school annual day",
        "He had a baby girl yesterday",
    ],
    "personal_finance": [
        "I need to pay my home loan EMI",
        "Taking a personal loan for the house",
        "His credit card bill is overdue",
        "Struggling with money issues this month",
        "Can I get a salary advance?",
        "Need to file my income tax returns before July",
        "My car loan got approved",
        "She is in debt after the wedding",
        "EMI is due on the 5th",
        "Applied for an education loan",
    ],
}

NEGATIVE = [
    "performance issue in the search endpoint",
    "query performance dropped after the index change",
    "performance regression in the export job",
    "Release is out",
    "Deploy is out to staging",
    "The fix is out, please verify",
    "The server is down",
    "Build is off until the runner is back",
    "price hike on the ocean freight rates",
    "traffic hike at 9am caused the timeouts",
    "health check is failing on the pod",
    "hit the /health endpoint to confirm",
    "unhealthy pod in the staging cluster",
    "the service is sick, restart it",
    "cluster health is yellow",
    "kb promote the proposal after review",
    "promote the version to production",
    "the service terminated with exit code 137",
    "the job was killed by the OOM killer",
    "loan module needs a schema change",
    "Loan API returns 500 for empty body",
    "load balancer config is updated",
    "notice in the logs about the retry",
    "please leave a comment on the PR",
    "leave the PR open until CI passes",
    "model family is gpt style",
    "font family is not loading in the add-in",
    "family of services behind the gateway",
    "the alert was fired twice overnight",
    "bump the counter and increment the retry index",
    "pip install the requirements first",
    "I am sick of this bug, fixing it now",
    "tech debt in the sync module is growing",
    "the debt ledger needs a migration",
    "bonus points for adding a test",
    "Reviewed the PR, comments added",
    "Please share the invoice for shipment 4521",
    "Meeting moved to 4pm, join the call",
    "I am joining the standup in two minutes",
    "He is joining the call late",
    "Will join Zoom in a minute",
    "Staging is off, deploy is paused",
    "baby steps first, then the full migration",
    "child process exits with code 1",
    "parent task waits for the child task",
    "Can you review the leave management flow in the HR app spec",
    "mother node restarts after failover",
    "service is out of memory",
    "Rate limit hike requested for the API key",
    "EMI calculator page has a layout bug",
    "personal access token expired",
    "The cron job raises an alert at midnight",
    "raise a ticket for the failing test",
    "Container is not performing well under load",
    "database health dashboard shows lag",
    "Release was promoted to prod at 5pm",
    "Image was promoted to the registry",
    "Customer asked for a quote on the container booking",
    "The bank statement parser fails on page two",
    "terminated the stuck worker and restarted",
    "That is a headache to debug",
]


@pytest.mark.parametrize("category", FILTER_KINDS)
def test_positive_corpus_hits_its_category(category):
    assert len(POSITIVE[category]) >= 6
    misses = [t for t in POSITIVE[category] if default_hit(t, (category,)) != category]
    assert misses == []


@pytest.mark.parametrize("category", FILTER_KINDS)
def test_positive_corpus_hits_term_hit(category):
    cfg = FilterConfig(never_store=(category,), terms={})
    assert all(term_hit(t, cfg) == category for t in POSITIVE[category])


def test_negative_corpus_is_large_and_passes_every_category():
    assert len(NEGATIVE) >= 40
    hits = [(t, default_hit(t)) for t in NEGATIVE if default_hit(t) is not None]
    assert hits == []


def test_every_category_has_a_tuple_of_compiled_detectors():
    from eos_kb.comms import filter as f

    assert set(f._COMPILED) == set(FILTER_KINDS)
    assert all(isinstance(v, tuple) and v for v in f._COMPILED.values())


def test_categories_argument_limits_detectors():
    assert default_hit("I have a family emergency", ("leave",)) is None
    assert default_hit("I have a family emergency", ("family",)) == "family"


def test_scrub_text_removes_only_private_sentences():
    text = "Rahul resigned last week. The export job fails on retry.\nPlease review PR 42."
    out, removed = scrub_text(text, CFG)
    assert removed == ["role_change_of_person"]
    assert out == "The export job fails on retry.\nPlease review PR 42."


def test_work_text_is_returned_unchanged():
    text = "Release is out. Loan module health check passed; kb promote done."
    assert scrub_text(text, CFG) == (text, [])


def test_sick_of_bug_and_tech_debt_are_work():
    assert default_hit("I am sick of this flaky test") is None
    assert default_hit("I am sick today") == "leave" or default_hit("I am sick today") == "health"


@pytest.mark.parametrize("text", [
    "Asks you to approve and merge a promotion PR",
    "A promotion PR is reversible by revert",
    "Approve the promotion PRs from dev to staging",
    "the promotion pipeline is red",
])
def test_promotion_of_code_is_work(text):
    assert default_hit(text) is None


def test_promotion_of_person_hits():
    assert default_hit("Rahul is up for promotion this cycle") == "role_change_of_person"
    assert default_hit("He got a promotion") == "role_change_of_person"


# Realistic work asks that must never be cut: a false hit removes an ask sentence at sync (no card).
WORK_ASKS = [
    "Please prep slides for the quarterly review on Friday",
    "Year-end review deck needs your sign off",
    "We are moving to Postgres next sprint, can you approve the plan?",
    "We are switching to Grafana",
    "Deploys will be off until Monday",
    "Can you enable this for our premium customers?",
    "Your savings report for the client is ready",
    "The p99 latency is below expectations",
    "Customer offboarding flow needs a redesign",
    "Moved to the head of the queue",
    "Can you approve the rollout plan?",
    "Please approve the PR before EOD",
    "Review the migration script and share comments",
    "Can you review the quarterly numbers for the carrier scorecard?",
    "Deploy the hotfix to staging and confirm",
    "Please deploy this to prod after the sync",
    "Enable the new tracking flag for all customers",
    "Can we enable this for the enterprise tier?",
    "Move the ticket to the next sprint",
    "We are moving the cron to Celery beat",
    "We are moving to Kafka for the events",
    "Switch to the new API key before Monday",
    "We are switching to Datadog for alerts",
    "Switching to Terraform next quarter, please review the plan",
    "Staging is off until the migration finishes",
    "The runner is off until Monday",
    "Jenkins is off until the upgrade is done",
    "Please check the performance of the query on prod",
    "Performance of the export service dropped after the release",
    "Check the performance review of the new index",
    "Expectations of the API are unclear, please document them",
    "The service is not meeting the SLA expectations",
    "Latency is below expectations after the cache change",
    "The new model is underperforming on the eval set",
    "Grafana is underperforming for two months, can we replace it?",
    "Share the savings estimate for the logistics contract",
    "Premium plan pricing page needs an update",
    "The insurance premium calculation for the cargo policy is wrong",
    "Can you approve the 10% hike on the ocean freight rate?",
    "Rate hike requested by the carrier for the Mumbai lane",
    "Raise a ticket for the failed upload",
    "I want the raise exception handled in the retry loop",
    "Take-home test for the backend role is ready",
    "Counter offer from the carrier arrived, please review",
    "We passed on the request to the vendor",
    "Go through the cold storage bucket policy",
    "Please clear the tech debt in the sync module",
    "Closing the loan ticket after the fix",
    "Our family of services needs a common timeout",
    "Check the health of the cluster before the deploy",
    "Your health check endpoint returns 500",
    "Our health-check job fails at midnight",
    "Last working day of the month is the billing cut-off",
    "Notice period for the supplier contract is 30 days",
    "The release was promoted to prod yesterday",
    "Grafana got promoted to the shared cluster",
    "We promoted the build to staging",
    "Terminate them if they hang for more than 5 minutes",
    "The delete operation on our table is slow",
    "He is joining the call at 4pm as a reviewer",
    "I will join Zoom as host after the standup",
    "Can you share the Q4 review notes?",
]


@pytest.mark.parametrize("text", WORK_ASKS)
def test_work_asks_are_not_hit(text):
    assert default_hit(text) is None
    assert scrub_text(text, CFG) == (text, [])


def test_work_asks_corpus_is_large():
    assert len(WORK_ASKS) >= 40


@pytest.mark.parametrize("text,category", [
    ("He is moving on from the company next month", "role_change_of_person"),
    ("She is joining Google as a senior engineer", "role_change_of_person"),
    ("He got a job offer from a competitor", "role_change_of_person"),
    ("His performance review is on Friday", "performance_of_person"),
    ("He is underperforming and needs a PIP", "performance_of_person"),
    ("Pay my insurance premium by Friday", "personal_finance"),
    ("My savings account is empty this month", "personal_finance"),
    ("My home loan EMI is due", "personal_finance"),
    ("He has a bad cold and will be offline", "health"),
    ("I am off tomorrow", "leave"),
])
def test_anchored_private_text_still_hits(text, category):
    if category is None:
        pytest.skip("not covered on purpose")
    assert default_hit(text) == category
