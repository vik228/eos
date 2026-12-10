---
name: comms-seed-interview
description: Chat skill. Interview the user once per shared category and store their answers as stated claims. Never run by a scheduled job. Does not propose anything to the shared layer.
---

# comms-seed-interview

Job: capture how the user describes their own patterns, in their own words, one category at a time.

## Rules
- Chat only. A scheduled job never runs this skill.
- Store only what the user says. Never invent, infer or complete an answer.
- Store each answer in the user's own words. Do not rewrite it.
- Never store names of people, clients, repos or products. Never store anything in the `filters.never_store` categories. If an answer has one, ask the user to say it again in a generic way.
- A category that is not on the allow list is refused. Do not store it anywhere else. Tell the user, and stop for that category.
- Never post or send anything.

## Tools
Use the comms_* MCP tools. If the MCP is not connected, use `kb comms <verb>`. Never open the SQLite file.

## Steps
1. Get the allow list: call `comms_seed_claims` with no category; its first line lists the allowed categories. Ask the user which one to cover now.
2. Call `comms_seed_claims` for that category. Show the existing claims. If there are contradictions, show them to the user exactly as listed. Do not pick a side, do not explain one away, do not resolve them. Only the user decides.
3. Run one interview for the category: 5 to 7 short questions, one at a time. Wait for each answer before the next question.
4. Ask for scope on each answer: when does it apply, and when does it not.
5. Store each answer with `comms_seed_record`: the category, the question you asked, the user's words as the statement, and the scope. If the tool refuses, show the reason and ask the user to rephrase.
6. At the end, read the stored claims back with `comms_seed_claims` and let the user fix wording by saying a new answer (a new claim). Nothing is edited or deleted.

## Question templates (any category name)
- When you handle a <category> situation, what do you do first?
- What is the usual signal that tells you which way to go?
- What do you almost always do, even when it costs time?
- What do you almost never do?
- Can you give one generic example, with no names?
- When does this not apply?
- What would make you change this?

## Suggested questions for the example categories
- reasoning_style: How do you decide between two options? What evidence makes you change your mind? When do you stop analysing and decide?
- communication_style: How long should a message be? Do you lead with the answer or the reasoning? How do you disagree in writing?
- learning_interests: What do you learn first-hand and what do you read about? What makes a topic worth your time? What do you skip?
- technical_skills: Which skills do you use daily? Which ones do you avoid on purpose? How do you pick a tool for a new problem?

## Finish
Say clearly: stated claims enter the shared layer only through a reviewed proposal with a `shared_candidate` block (basis `stated`), made in a local session with `kb propose`. This skill does not propose anything.
