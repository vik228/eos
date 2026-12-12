from __future__ import annotations

import re
from dataclasses import dataclass

from .config import FILTER_KINDS, FilterConfig
from .errors import CommsError


@dataclass(frozen=True)
class FilterPart:
    text: str
    category: str | None = None
    unsure: bool = False


@dataclass(frozen=True)
class FilterResult:
    text: str | None
    filtered_parts: int
    dropped_whole: bool


def parse_parts(raw: object) -> tuple[FilterPart, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise CommsError("parts must be a non-empty list", "parts")
    parts: list[FilterPart] = []
    for i, item in enumerate(raw):
        key = f"parts[{i}]"
        if not isinstance(item, dict):
            raise CommsError(f"{key} must be an object", key)
        extra = set(item) - {"text", "category", "unsure"}
        if extra:
            raise CommsError(f"{key}.{sorted(extra)[0]} is not a known field", f"{key}.{sorted(extra)[0]}")
        text, category, unsure = item.get("text"), item.get("category"), item.get("unsure", False)
        if not isinstance(text, str):
            raise CommsError(f"{key}.text must be a string", f"{key}.text")
        if category is not None and not isinstance(category, str):
            raise CommsError(f"{key}.category must be a string or null", f"{key}.category")
        if not isinstance(unsure, bool):
            raise CommsError(f"{key}.unsure must be true or false", f"{key}.unsure")
        parts.append(FilterPart(text, category, unsure))
    return tuple(parts)


# Built-in patterns per never_store category. English (incl. Indian English), word-bounded,
# case-insensitive unless marked (?-i:...). Each detector is about a person's private matter, never a
# system or a work item. Precision over recall: a false hit cuts an ask sentence at sync (no card), which is worse
# than a miss. So a bare ambiguous word (sick, loan, family, promote, notice, hike, review, premium, savings, moving to)
# only counts next to a person anchor (he/she/my/his/her, a first name) or an explicit HR/employer/personal cue.
# They run in addition to the terms configured in comms.yaml.
_TIME = r"(?:today|tomorrow|this week|next week|till|until|sick|on (?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)\w*)"
_WORK_WORDS = (
    "Release|Releases|Deploy|Deploys|Deployment|Build|Server|Version|Hotfix|Patch|Fix|PR|Feature|Update|Service|Job|"
    "Cron|Sync|Prod|Production|Staging|Dashboard|Report|App|API|Branch|Migration|Change|Alert|Pipeline|"
    "Image|Model|Agent|Bot|Flag|Test|Tests|Site|System|Cluster|Queue|Worker|"
    "It|This|That|These|Those|There|Here|What|Which|Who|All|Everything|Nothing|Something|The|Our|Your|My|"
    "Query|Index|Cache|Redis|Postgres|Database|Pod|Node|Kafka|Mongo|Celery|Sidekiq|Page|Endpoint|Table|View|"
    "Function|Script|Code|Task|Lambda|Search|Filter|Metric|Load|Latency|Network|Internet|Wifi|Power|Trigger|"
    "Event|Webhook|Rule|Notification|Case|Proposal|Draft|Nova|Process|Instance|Session|Connection|Container|"
    "Pending|Candidate|Thread|Card|Ticket|Issue|Task|Module|Package|Library|Module|Config|Setting|Settings|"
    "Grafana|Datadog|Jenkins|Docker|Kubernetes|Terraform|Prometheus|Elastic|Elasticsearch|Snowflake|Airflow|Spark|"
    "Flink|Nginx|Linux|Python|Java|Github|Gitlab|Jira|Slack|Google|AWS|GCP|Azure|Vercel|Sentry|Metabase|Cube|"
    "Keycloak|Rabbitmq|Litellm|Openfga|Gemini|Claude|Codex|Perplexity|Stripe|Shopify|Salesforce|Hubspot|Notion|"
    "Figma|Zoom|Gmail|Drive|Docs|Sheets|Excel|Outlook|Chrome|Safari|Android|Windows|Weaviate|Cloudflare|Heroku|"
    "Vault|Consul|Istio|Envoy|Helm|Argo|Maven|Gradle|Webpack|Babel|Fastapi|Django|Rails|Ruby|Rubocop|Pytest|Alembic"
)
_NOT_WORK = rf"(?!(?i:{_WORK_WORDS})\b)"
_NAME = rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+)"
_PRON = r"\b(?:i|he|she|we|they|you)"
_P1 = r"\b(?:i|he|she)"
_BE = r"(?:\s+(?:is|am|are|was|were|has been|have been|had been|will be|got|gets|get|being|been)|['\u2019](?:m|s|re|ve|ll be|d been))?"
_BE_REQ = r"(?:\s+(?:is|am|are|was|were|has been|have been|had been|will be|got|gets|get|being|been)|['\u2019](?:m|s|re|ve|ll be|d been))"
_WHO = rf"(?:{_PRON}|{_NAME}){_BE}"
_WHO_BE = rf"(?:{_PRON}|{_NAME}){_BE_REQ}"
_MY = r"(?:my|his|her)"
_NAME_S = rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+['\u2019]s)"
_TITLE = r"(?:senior|sr|junior|jr|lead|manager|sde|sde-?\d|staff|principal|director|vp|team lead|tech lead|architect|associate|analyst|engineer)"
_NOT_ENV = (r"(?=\s*(?:[.,;!?]|$)|\s+(?:last|yesterday|today|this|and|after|before|recently|again|in (?:the )?(?:last|this)|"
            r"(?:to|as|into|from) (?:the )?(?:a |an )?" + _TITLE + r"\b))")
_PROMO_TAIL = (r"(?!\s+(?:pr|prs|pipeline|workflow|job|branch|merge|build|release|step|stage|gate|flow|process|request|code|rules?|"
               r"engine|banner|price|pricing|campaign|offers?|page|module|api))")
_LOAN_TAIL = (r"(?!\s+(?:module|api|service|product|flow|engine|calculator|app|application|applications|data|table|status|id|type|score|"
              r"ledger|system|portfolio|book|origination|approvals?|eligibility|offers?|rates?|customers?|requests?|cases?|team|"
              r"underwriting|disbursals?|disbursements?|report|dashboard|page|screen|feature|logic|workflow))")

DEFAULT_PATTERNS: dict[str, tuple[str, ...]] = {
    "leave": (
        r"\b(?:out of (?:the )?office|ooo|pto|day off|days off|vacation|on leave|sick leave|annual leave|"
        r"maternity leave|paternity leave|casual leave|earned leave|privilege leave|medical leave|"
        r"bereavement leave|leave of absence|loss of pay|lop)\b",
        rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+) (?:is|are) (?:out|away|off) {_TIME}\b",
        rf"(?-i:\b{_NOT_WORK}[A-Z][a-z]+) (?:is|are) (?:out|away|off)(?=\s*(?:[;,.:]|$))",
        r"\bowner (?-i:[A-Z][a-z]+) is (?:out|away|off)\b",
        rf"\b(?:i am|i'm|we are|he is|he's|she is|she's|they are|i will be|i'll be) (?:out|away|off) {_TIME}\b",
        r"\b(?:on|taking|take|taken|took|applied for|apply for|applying for|planning|going on|gone on|proceed on) "
        r"(?:a |an |my |his |her |some |few |two |three |\d+ )?(?:leaves?|half[- ]day|comp[- ]?off|sick day|"
        r"casual leave|holiday|holidays|vacation)\b",
        r"\bcomp[- ]?offs?\b",
        r"\b(?:out|off|home|called in|calling in) sick\b",
        r"\bwfh (?:due to|because of)\b|\bwork(?:ing)? from home (?:due to|because of)\b",
        rf"{_P1}(?:['\u2019](?:ll)|\s+(?:will|shall))?(?:\s+be)? back (?:on|from|by|after) "
        r"(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)\w*",
        r"\bback from (?:leave|vacation|holiday|pto|a break)\b",
        r"\b(?:will be|am|is|are|going to be) (?:on|taking) (?:a )?(?:break|holiday)\b(?= (?:from|till|until|for))",
        rf"{_P1}(?:['\u2019]m|['\u2019]s|\s+(?:am|is|are))? (?:unavailable|not available|offline) (?:today|tomorrow|till|until|this week|next week|on (?:mon|tue|wed|thu|fri|sat|sun)\w*)",
    ),
    "compensation": (
        r"\b(?:salary|salaries|appraisals?|ctc|bonus(?! points?)|bonuses|payslips?|pay ?slips?|stipend|"
        r"esops?|gratuity|provident fund|epf|form[- ]16|variable pay|underpaid|overpaid|"
        r"offer letter|take[- ]home (?:salary|pay|amount)|"
        r"pay (?:raise|rise|cut|hike|revision|scale|structure|band))\b",
        rf"\b(?:{_MY}|their|annual|yearly|appraisal|salary|pay|ctc) hike\b",
        r"\b(?:got|get|gets|getting|received|receive|expecting|expect|deserve|deserves|asked for|asking for|ask for|denied) "
        r"(?:a |an |any |no |my |his |her )?(?:good |big |fat |decent |\d+ ?%[- ]?)?hike\b"
        r"(?!\s+(?:in|on|of)\s+(?:the |our |your )?(?:price|prices|rate|rates|traffic|fee|fees|cost|costs|tariff|freight|fuel|volume|load|latency|limit|limits|usage))",
        r"\bhike (?:in|of) (?:my|his|her|their|the|our) (?:pay|salary|ctc|compensation)\b",
        rf"\b(?:{_MY}|their|annual|yearly|salary|pay) increments?\b(?! (?:by|of 1|the|counter|\w+ (?:counter|index)))"
        r"(?= (?:letter|cycle|is|was|came|due|this|next|percent|%)|[.,;!?]|$)",
        r"\b(?:got|get|getting|gave|give|giving|asked for|asking for|ask for|deserve|deserves|want|wants|expect|expecting|denied|"
        r"received|receive) (?:a |an |any |no |my |his |her |the )(?:pay )?raise\b"
        r"(?=\s*(?:[.,;!?]|$)|\s+(?:in|of|for|from|after|last|this|next|at|during|because|but|and|when|since|yet|already)\b)",
        r"\braise in (?:my|his|her|their|the) (?:pay|salary|ctc)\b",
        r"\b(?:pay|compensation|salary|ctc) (?:discussion|negotiation|revision|review|cut|hike)\b",
        r"\b(?:joining|retention|performance|festive|diwali|annual|year[- ]end|variable) bonus\b",
    ),
    "performance_of_person": (
        r"\b(?:annual|mid[- ]year|year[- ]end|yearly|half[- ]yearly) performance (?:review|rating|appraisal|evaluation|cycle)s?\b",
        r"\b(?:my|his|her|their|your) (?:annual |yearly |mid[- ]year |year[- ]end )?performance "
        r"(?:review|rating|appraisal|evaluation|feedback|cycle|talk|conversation|discussion|meeting)s?\b",
        rf"{_NAME_S} performance (?:review|rating|appraisal|record|history)\b",
        r"\bperformance (?:appraisal|improvement plan)s?\b",
        r"\b(?:on|under|his|her|their|my|has|have|had|got) (?:a |the )?(?-i:PIP)\b(?!\s+(?:install|package|packages|freeze|version|cache|config|requirements|dependency|dependencies))",
        r"\b(?:his|her|their|my) improvement plan\b",
        rf"{_P1}{_BE}\s+(?:(?:consistently|continuously|still|clearly|really|badly|currently|not|n['\u2019]t)\s+)*"
        r"(?:under-?perform\w*|(?:not|n['\u2019]t) performing|performing (?:poorly|badly|below|worse)|"
        r"struggling to (?:perform|deliver|keep up)|a (?:poor|low|bottom|weak) performer)\b",
        rf"\b{_NAME}{_BE_REQ}\s+(?:consistently |continuously |still |clearly |really |badly )?"
        r"(?:under-?perform\w*|(?:not|n['\u2019]t) performing)\b(?=.*\bfor (?:the )?(?:last |past )?(?:\w+ )?(?:quarters?|months?|cycles?|years?)\b)",
        r"\bfeedback (?:on|about|for|regarding) (?:his|her) (?:performance|work|output|attitude|behaviou?r)\b",
        rf"\bfeedback (?:on|about|for|regarding) {_NAME_S} (?:attitude|behaviou?r)\b",
        r"\b(?:my|his|her) (?:overall )?performance (?:is|has|was|dipped|issues?|concerns?|problems?|review|rating|feedback|"
        r"improv\w*|drop|dropped|dip|needs|isn['\u2019]t|is not|record|history)\b",
        r"\bperformance (?:issues?|concerns?|problems?|gaps?|feedback) (?:with|about|regarding|of|for|on) (?:him|her|a team member|an employee|the employee|my (?:report|team ?mate))\b",
        r"\b(?:put|placed|place|putting|move|moved|moving) (?:him|her|them) on (?:a |the )?(?:(?-i:PIP)|improvement plan|performance plan)\b",
        r"\b(?:warning letter|show[- ]cause notice|written warning)\b",
        r"\b360(?:[- ]degree)? (?:review|feedback)\b|\bskip[- ]level (?:feedback|ratings?)\b|\b(?:mid[- ]year|year[- ]end) (?:ratings?|appraisal)s?\b",
        r"\bappraisal (?:rating|cycle|review|meeting|letter|discussion)s?\b",
        r"\b(?:rated|rating(?:s)? (?:of|for)) (?:him|her|them|me) (?:as )?(?:needs improvement|below expectations|meets expectations|exceeds expectations|\d(?:\.\d)?(?:/5)?)\b",
        r"\b(?:he|she)(?:['\u2019]s| is| was)? (?:not meeting|below|not exceeding|exceeding) (?:his |her |the )?(?:manager['\u2019]s )?expectations\b",
    ),
    "role_change_of_person": (
        r"\b(?:resigned|resignations?|resigning|resign(?= from| and| today| yesterday| effective| next)|"
        r"(?:his|her|my|their|your|serving|during|under) notice period|"
        r"(?:my|his|her|their) last working day|(?:my|his|her|their) last day (?:at|in|with)|serving (?:his |her |my |their )?notice|serve (?:his |her |my |their )?notice|"
        r"serving the notice|laid off|lay[- ]?offs?|laying off|relieving letter|exit interview|"
        r"notice buy ?out|buy ?out of (?:the )?notice|full and final|f&f)\b",
        rf"\b(?:he|she|i)\b{_BE_REQ}\s+(?:fired|sacked)\b|\b{_NAME}{_BE_REQ}\s+(?:fired|sacked)(?=\s*(?:[.,;!?]|$)|\s+(?:from|by|last|yesterday|today|this week|after|because)\b)",
        r"\b(?:got|get|gets|getting) (?:him|her|them) (?:fired|sacked)\b",
        r"\b(?:fired|fire|firing|sacked|sack|terminated|terminate|terminating|let go) (?:him|her|an employee|the employee|my (?:report|reportee))\b",
        r"\b(?:fired|sacked) (?:from|by) (?:the )?(?:company|org|organi[sz]ation|job)\b",
        rf"\b{_WHO}\s+(?:leaving|quitting|exiting|moving on from) (?:the |this |our )?(?:company|org|organi[sz]ation|job|firm|us|team)\b",
        r"\b(?:quit|quitting) (?:the |his |her |my )?(?:job|company)\b",
        rf"\b{_WHO_BE}\s+(?:promoted|demoted|redesignated)\b{_NOT_ENV}",
        rf"\b(?:got|get|getting|being|gets) (?:him |her |them )?(?:promoted|demoted)\b{_NOT_ENV}",
        rf"\b(?:promoted|promotion|demoted|demotion|elevated|redesignated) (?:to|as|into) (?:the )?(?:a |an )?{_TITLE}\b",
        rf"\b(?:{_MY}|their|up for|due for) (?:promotion|demotion)\b{_PROMO_TAIL}",
        rf"\b(?:got|get|getting|deserve|deserves|give|gave|giving|wants?|asked for|asking for) (?:a |the )?(?:promotion|demotion)\b{_PROMO_TAIL}",
        r"\bpromotion (?:cycle|letter|committee)\b",
        r"\b(?:employee|employment) (?:termination|terminated)\b|\btermination (?:letter|notice|of (?:his|her|their|my|the|an) (?:employment|services|contract)|of employment)\b",
        r"\b(?:he|she|i) (?:was|were|got|is|are|have been|has been|will be|am|get|gets) terminated\b",
        r"\b(?:my|his|her) termination (?:letter|date|notice|is|was|came)\b",
        rf"\b{_WHO}\s+(?:joined|joining|going to join)\s+"
        r"(?!(?i:us|our|the|this|that|a|an|in|on|at|from|today|tomorrow|call|meet|standup|sync|huddle|chat|session|channel|thread|slack|"
        r"zoom|meeting|late|now|you|me|them|him|her|team|my|his|their|mon|tue|wed|thu|fri|sat|sun|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|"
        r"gather|discord|webex|jitsi)\b)"
        r"(?-i:[A-Z][\w&.-]+)\s+(?:as (?:a |an |the )?\w+|after (?:the |his |her |my )?(?:notice|resign)|from (?:next|\d))",
        r"\b(?:got|have|received|accepted|accepting|take|taking) (?:an? |another |a better |the )job offer\b",
        r"\b(?:got|have|received|accepted|accepting) (?:an? |another |a better )offer from (?:a |another |the )?(?:startup|company|competitor|firm|employer)\b",
    ),
    "health": (
        r"\b(?:unwell|illness(?:es)?|fever|feverish|hospital(?:i[sz]ed|i[sz]ation)|surgery|surgeon|migraine|dengue|typhoid|malaria|"
        r"food poisoning|chemo(?:therapy)?|cancer|tumou?r|diabetes|diabetic|asthma|blood pressure|injur(?:y|ies|ed)|"
        r"fracture[ds]?|sprain(?:ed)?|burn[- ]?out|mental health|therapist|get well soon|speedy recovery|"
        r"viral (?:fever|infection)|stomach (?:flu|infection|bug)|vomiting|diarrh?oea|ambulance)\b",
        r"\bcovid(?:[- ]?19)?[- ](?:positive|negative|test|infected|symptoms|case)\b|\btested positive\b|\b(?:have|has|had|got|caught|having) covid\b",
        r"\bdoctor['\u2019]?s? (?:appointment|visit|advice|said|told|consult\w*)\b|\b(?:see|seeing|visit|visiting|visited|consult|consulting|consulted|"
        r"going to|went to|gone to) (?:a |the |my |his |her )?(?:doctor|dentist|clinic|hospital|physician)\b",
        r"\bmedical (?:emergency|reasons?|issues?|condition|appointment|check[- ]?up|history|procedure|treatment|attention)\b",
        rf"\b(?:{_MY}|personal|some|certain|serious|major|minor|due to|because of) health (?:issues?|problems?|reasons?|conditions?|emergency|concerns?|scare|status)\b(?!\s*(?:check|endpoint|probe|dashboard|score|api))",
        r"\b(?:due to|because of|for) health (?:issues?|problems?|reasons?|conditions?)\b",
        r"\b(?:take care of|taking care of|about|worried about|concerned about) (?:my|his|her|your) health\b(?![-\s]*(?:check|endpoint|probe|status|dashboard|score|api|monitor|metrics?|alerts?|page|route))"
        r"|\b(?:my|his|her) health\b(?![-\s]*(?:check|endpoint|probe|status|dashboard|score|api|monitor|metrics?|alerts?|page|route))",
        rf"{_PRON}(?:['\u2019](?:m|s|re|ve))?(?:\s+(?:am|is|are|was|were|been|has been|have been|feeling|feel|feels|got|gets|getting|fell|fallen|gone))?(?:\s+(?:very|so|quite|bit|a bit|really|too|badly|pretty|extremely|still))?"
        r"\s+(?:ill|sick|unwell|injured|not well|not feeling well|under the weather|nauseous|dizzy|feverish|down with)\b(?!\s+(?:of|and tired|to death|from)\b)",
        rf"\b{_NAME}{_BE}\s+(?:sick|unwell|ill|injured|hospitali[sz]ed|not well|not feeling well|under the weather)\b(?!\s+(?:of|and tired|to death)\b)",
        r"\bnot feeling (?:well|good|great|fine|up to)\b|\bfeeling (?:sick|unwell|ill|feverish|dizzy|nauseous|weak|under the weather)\b",
        r"\bdown with (?:fever|cold|flu|covid|viral|cough|infection)\b|\b(?:have|has|had|got|caught|having|catch) (?:a |an |the )?(?:cold and cough|bad cold|cold|cough|flu|infection|stomach (?:ache|pain)|"
        r"headache and|toothache|backache|back pain|chest pain|body ache|body pain|sore throat|bad back)\b(?!\s+(?:of|from|storage|start|boot|cache|path|tier|data|standby|run|chain|read|backup|archive|email|call|outreach|lead))",
        r"\b(?:back|chest|neck|stomach|knee|tooth|body|joint|muscle|leg|shoulder) (?:pain|ache)s?\b",
        r"\brecover(?:ing|ed|y) from (?:surgery|illness|covid|fever|injury|an operation|the operation|a surgery|an injury|infection)\b",
        r"\b(?:my|his|her) (?:\w+ )?(?:injury|surgery|medication|medicines?|prescription|blood (?:report|test)s?|checkup|check-up)\b",
        r"\b(?:got|get|getting|got an?) (?:injured|hurt|operated|admitted|a (?:fracture|surgery|operation))\b",
        r"\b(?:admitted|admit(?:ted)?) (?:to|in|at) (?:the |a )?(?:hospital|icu|clinic)\b",
        r"\bsick (?:day|days|note)\b",
    ),
    "family": (
        r"\b(?:family (?:emergency|function|reasons?|commitments?|obligations?|get[- ]?together)|"
        r"(?:death|demise|bereavement|loss) in (?:the |my |his |her |our )?family|passed away|passing away|"
        r"funeral|last rites|cremation|bereavement|condolences|shra?ddh|wedding|marriage|shaa?di|sangeet|mehendi|baraat|"
        r"engagement ceremony|maternity|paternity|pregnan(?:t|cy)|newborn|baby shower|naming ceremony|baby (?:boy|girl|born|arrived|is due)|"
        r"(?:got|getting|get) married|expecting (?:a |their |our |my )?(?:baby|child|twins|first))\b",
        r"\b(?:had|having|have|got|has|expecting|welcome[d]?|welcoming|with) (?:a |their |our |my |his |her )?(?:new )?(?:baby|newborn|infant|toddler)\b(?! steps)",
        r"\b(?:due to|because of|have a|had a|has a|having a|my|his|her|personal and|urgent) family "
        r"(?:event|matters?|issues?|trip|problems?|visit|occasion|situation|wedding|vacation|holiday|time|illness|crisis|work|stuff|thing|things|do|dinner|party|lunch)\b",
        r"\bmembers? of (?:my|his|her) family\b",
        r"\b(?:my|his|her) (?:(?:elder|younger|little|big|older|late|eldest|youngest|only|in-law) )?(?:wife|husband|spouse|mother|mom|mum|mummy|father|dad|papa|son|daughter|kid|kids|"
        r"child|children|brother|sister|grandmother|grandfather|grandma|grandpa|nani|nana|dada|dadi|uncle|aunt|aunty|cousin|in-laws?|"
        r"mother-in-law|father-in-law|parents|family|baby|newborn|fianc[eé]e?)\b(?!\s+(?:process|processes|node|nodes|row|rows|task|tasks|thread|threads|class|classes|component|components|table|tables|element|elements|record|records|pod|pods|job|jobs|object|objects|account|accounts|window|windows|item|items|of|view|menu|page|worker|workers|folder|directory|entity|entities|resource|resources|span|spans|stream|streams|workflow|workflows|ticket|tickets|id|ids))",
        r"\b(?:family (?:is|are) (?:visiting|coming|in town))\b",
    ),
    "personal_finance": (
        rf"\b(?:personal|home|car|bike|education|gold|housing|student|vehicle|auto|business) loans?\b{_LOAN_TAIL}",
        rf"\b{_MY} (?:\w+ )?loans?\b{_LOAN_TAIL}",
        rf"\b(?:took|taken|taking|applied for|apply for|applying for|repaying|repay|repaid|paid off|pre-?clos\w+) (?:a |an |my |his |her )(?:\w+ )?loans?\b{_LOAN_TAIL}",
        r"(?-i:\bEMIs?\b)(?!\s+(?:calculator|schedule|module|api|table|plan|logic|engine|service|flow|breakup|amortization|option|options|payment (?:api|flow)))",
        r"\bcredit card (?:bills?|dues?|outstanding|debt|emi)\b|\b(?:my|his|her) credit cards?\b",
        r"\b(?:in|clear|clearing|repay|repaying|pay off|paying off|paid off|get out of|credit card|personal|heavy|huge|my|his|her) debts?\b",
        r"\b(?:money|cash) (?:issues?|problems?|trouble|crunch|crisis)\b",
        r"\b(?:salary|pay) advance\b|\badvance (?:salary|pay)\b",
        r"\b(?:short of money|borrow(?:ed|ing)? (?:some |a little )?money|lend (?:me |him |her |us )?(?:some )?money|lent (?:me |him |her )?money)\b",
        r"\b(?:my|his|her) (?:income )?(?:tax(?:es)? (?:filing|returns?|refund|notice|saving)s?|tax(?:es)?|itr|investments?|savings(?: account)?|mutual funds?|sips?|insurance(?: premium)?|credit score|cibil(?: score)?|mortgage|rent|bank (?:balance|account|statement)|fd|fixed deposit|demat)\b(?!\s+(?:report|module|api|service|dashboard|page|screen|flow|calculator|data|table|feature))",
        r"\b(?:health|life|car|bike|vehicle|term) insurance premiums?\b",
        r"(?-i:\bITR\b)(?!\s+(?:module|api|service|filing api))|\bincome tax returns?\b|\b(?:filing|filed|file) (?:my |his |her |personal )?(?:income )?tax(?:es)? returns?\b",
        r"\bpersonal expenses\b",
    ),
}
_COMPILED = {cat: tuple(re.compile(p, re.I) for p in pats) for cat, pats in DEFAULT_PATTERNS.items()}
_SENTENCE_SPLIT = re.compile(r"((?<=[.!?;])\s+|\s\|\s)")


def default_hit(text: str, categories: tuple[str, ...] | list[str] | None = None) -> str | None:
    for category, patterns in _COMPILED.items():
        if categories is not None and category not in categories:
            continue
        if any(p.search(text) for p in patterns):
            return category
    return None


def term_hit(text: str, cfg: FilterConfig) -> str | None:
    """Return the category of the first hit in text, else None.

    Checks the configured terms, then the built-in default patterns for every category in
    cfg.never_store.
    """
    for category, words in cfg.terms.items():
        for word in words:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I):
                return category
    return default_hit(text, cfg.never_store)


def scrub_text(text: str | None, cfg: FilterConfig | None = None,
               categories: tuple[str, ...] | None = None) -> tuple[str | None, list[str]]:
    """Remove each sentence that hits a term or default pattern. Returns (text, categories removed).

    Only the hit sentences go. Every other line and newline stays as it was; a line that becomes
    empty is dropped. With no cfg, the default patterns of `categories` (all when None) apply. None text when nothing is left.
    """
    if text is None:
        return None, []
    removed: list[str] = []
    out_lines: list[str] = []
    for line in text.split("\n"):
        parts = _SENTENCE_SPLIT.split(line)
        kept: list[tuple[str, str]] = []  # (sentence, separator that followed it)
        changed = False
        for i in range(0, len(parts), 2):
            sentence = parts[i]
            sep = parts[i + 1] if i + 1 < len(parts) else ""
            category = (term_hit(sentence, cfg) if cfg is not None else default_hit(sentence, categories)) if sentence.strip() else None
            if category is None:
                kept.append((sentence, sep))
            else:
                removed.append(category)
                changed = True
        if not changed:
            out_lines.append(line)
            continue
        rebuilt = "".join(sent + sep for sent, sep in kept[:-1]) + (kept[-1][0] if kept else "")
        if rebuilt.strip():
            out_lines.append(rebuilt)
    if not removed:
        return text, []
    return ("\n".join(out_lines).strip() or None), removed


def _has_term(text: str, cfg: FilterConfig) -> bool:
    return term_hit(text, cfg) is not None


def apply_filter(parts: tuple[FilterPart, ...] | list[FilterPart], cfg: FilterConfig) -> FilterResult:
    parts = tuple(parts)
    for part in parts:
        unknown = part.category is not None and part.category not in FILTER_KINDS
        if part.unsure or unknown:
            return FilterResult(None, len(parts), True)
    kept: list[str] = []
    cut = 0
    for part in parts:
        if part.category is not None and part.category in cfg.never_store:
            cut += 1
        elif _has_term(part.text, cfg):
            cut += 1
        elif part.text.strip():
            kept.append(part.text.strip())
    text = " ".join(kept).strip()
    return FilterResult(text or None, cut, False)
