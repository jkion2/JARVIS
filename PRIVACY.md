# JARVIS Privacy Policy

_Last updated: 2026-12-02_

JARVIS is a personal, self-hosted assistant. It is built and operated by one person for
their own use. It is not offered as a service to anyone else, and only its owner's
Discord account and Google account are ever connected to it.

## What data JARVIS accesses

- **Discord messages** that the owner sends to the JARVIS bot by direct message. Messages
  from anyone else are ignored and not stored.
- **Google Calendar events and Google Tasks** in the owner's own Google account, using
  Google's OAuth consent. JARVIS reads them to answer questions ("what's on today?") and
  creates or changes them only when the owner asks.
- **Weather data** from Open-Meteo for the owner's configured home location or for a place
  they ask about.

## Where data is stored and processed

- Conversation history, reminders and notes are stored in a SQLite database on the owner's
  own computer.
- The OAuth token that lets JARVIS access the Google account is stored only on the owner's
  computer. It is never committed to source control or shared.
- Language-model processing runs on a model hosted on the owner's own hardware (Ollama).
  Calendar, task and conversation data is **not** sent to any third-party AI service.
- Messages pass through Discord as the chat interface, under
  [Discord's privacy policy](https://discord.com/privacy).

## Sharing

JARVIS does not sell, share, or transfer any data to third parties. Data obtained from
Google APIs is used only to provide JARVIS's features to its owner. Its use complies with
the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
including the Limited Use requirements.

## Deleting data

- `!reset` in Discord deletes the conversation history. Notes and reminders can be deleted
  through JARVIS, or by deleting the local database file.
- Google access can be revoked at any time at https://myaccount.google.com/permissions.
  Doing so stops JARVIS from accessing the account.

## Contact

Questions: open an issue on this project's GitHub repository.
