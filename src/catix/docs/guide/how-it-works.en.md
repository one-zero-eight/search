# How catix works

## Which model does catix run on?

catix runs on Qwen3.5 9B, an open model that runs on InNoHassle's own GPU server (vLLM). It does not run on ChatGPT, Claude or DeepSeek chat models. Around it: search uses bge-m3 embeddings together with word search (BM25), and results are reranked by bge-reranker-v2-m3. Scanned documents are read by LightOnOCR-2-1B, with Tesseract as a fallback. Every message is first checked by the same model for prompt injection, abuse and spam; after repeated violations the assistant pauses answering for 15 minutes, doubling up to 24 hours.

## Where does catix take answers from?

- Documents: university regulations and documents, EduWiki, the sites of the university and Innopolis. New pages are checked every 6 hours, EduWiki every 6 days, sites and files weekly.
- Telegram and MAX study chats: the chats of your verified study group and the common chats.
- Your Moodle courses (materials, deadlines, exams, grades), synced by the InNoHassle browser extension.
- The academic calendar (КУГ).
- InNoHassle services read live: schedule, free rooms, music room, sport, clubs, events, When2Meet, the AI calendar.

## How does catix build an answer?

1. A question is up to 5000 characters, with up to 3 PDF, TXT or image files of up to 10 MB each.
2. catix searches documents, chats and Moodle in parallel, reads the pages it found and calls the services.
3. The answer cites each fact with a numbered source.
4. When the assistant is unavailable, plain search answers instead. Starting a question with `/search` or `/поиск` forces plain search.

## Which actions need confirmation?

Booking rooms and the music room, sport sign-up and check-in, the AI calendar, events, When2Meet and feedback. catix shows the exact parameters, you can edit them, and nothing changes until you confirm.

## What do the chat source modes mean?

- Saving messages: messages are saved and indexed for search.
- Searching on request: messages are not saved in catix's database; catix reads the chat when a question needs it.
- Disabled: the chat is not used.

Only the chats of your verified study groups plus the common chats are listed. To add a chat, ask catix to pass its link to the team (it leaves feedback after your confirmation) or use the feedback button; an admin confirms the chat and its group. The live list of chat sources is on https://innohassle.ru/catix/how-it-works.

## What happens to my data?

- Deleting a chat deletes its questions, answers and attachments.
- The Moodle token stays in the browser extension; grades are never shared with others; turning sync off deletes the synced data.
- 👍/👎 with an optional comment help improve answers.
