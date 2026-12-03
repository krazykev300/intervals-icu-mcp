# Privacy policy

Effective 1 December 2026.

This policy covers the Intervals Coach MCP app: a privately run copy of the
open-source [intervals-icu-mcp](https://github.com/krazykev300/intervals-icu-mcp)
server, which connects an AI assistant (Claude) to Intervals.icu. One person
runs it, for themselves and a few friends they invite. It is not a commercial
service, it is free, and nobody can sign up without being invited.

The app is an independent project. It is not made, endorsed or certified by
Intervals.icu. It is a training aid, not a medical, diagnostic or emergency
monitoring service.

## What the app does

You ask an AI assistant about your training. The assistant uses this app to
read your Intervals.icu data, suggest workouts, and, when you approve a change
in chat, update your calendar, wellness or logged sessions.

## What the app accesses, and why

When you connect, the app shows a consent page that links to this policy, then
Intervals.icu asks you to approve these permissions. The app asks only for
what its tools use:

| Permission | Why |
| --- | --- |
| **Activities** (read and write) | Read your activities, streams and curves to review training. Write only to log a session you ask it to log. |
| **Wellness** (read and write) | Read HRV, sleep, weight and other wellness data. Write only when you ask it to record something. |
| **Calendar** (read and write) | Read planned workouts, races and notes. Create, change or delete them only after you approve the change in chat. |
| **Workout library** (read) | Read your saved workouts so suggestions can reuse them. |
| **Settings** (read) | Read your profile, sport settings (FTP, thresholds, zones) and gear. |

Some of this, such as heart rate, HRV, sleep, weight and illness or injury
notes, is health data. The app reads it only to answer your questions.

The app reads data from Intervals.icu at the moment the assistant needs it. It
does not copy your training history anywhere.

## AI processing

The data the app reads is sent to the AI assistant you connected it to (for
example, Claude by Anthropic) as part of your conversation, so the assistant can
answer you. The assistant provider processes it under its own privacy terms,
which may involve servers outside your country. Whether your conversations are
used to improve that provider's models is set in your account with that
provider, not by this app.

This app does not train, fine-tune or evaluate any AI model on your data, and
does not send it to any other AI provider.

## What the app stores, and for how long

- **Your sign-in.** The access token Intervals.icu issues when you approve the
  app, plus your athlete id and name. The token is encrypted at rest on the
  server and used only to call Intervals.icu for you. It is kept until it
  expires, you disconnect, or you are removed.
- **Short-lived caches.** A few values (for example your timezone, and whether
  your sign-in is still valid) are kept in memory for up to five minutes so
  repeated requests are faster. They are keyed to your sign-in, so other users
  cannot see them, and they are gone when the server restarts.
- **Request logs.** The server's web log records the time, path and status of
  each request. It does not record your training data, tool inputs or tokens.
  Logs are rotated routinely and kept no longer than 30 days.

The app has no database of your activities, wellness or calendar.
Intervals.icu remains the record.

## Where your data goes

- **To the AI assistant you connect it to**, as described above.
- **Nowhere else.** Your data is never sold, shared for advertising, or passed
  to other third parties.
- **Data from other services.** Some data reaches Intervals.icu from other
  platforms with their own rules. The app keeps the source and device name
  Intervals.icu supplies (for example, activities recorded on Garmin devices are
  attributed to Garmin). Strava-synced activities are not available through the
  Intervals.icu API, and the app says so instead of guessing.

## Who can see it

The person who runs the server administers the machine it runs on. They can
technically read the server's stored tokens and logs, and they commit to using
them only to keep the service running. Other users of the same server cannot
see your data.

## Your control

- **Disconnect at any time.** Remove the app in Intervals.icu under Settings →
  Apps, or ask the person who runs the server to remove you. Once you
  disconnect, Intervals.icu rejects the app's token, and the app stops trusting
  your sign-in the first time it sees that rejection. It does not keep any other
  credential that could reach your account.
- **Deleting your Intervals.icu account** has the same effect.
- **Access and deletion.** Ask the person who runs the server for a copy of
  what the app holds about you, or for it to be deleted. When you are removed,
  your stored token is deleted. Nothing else about you is kept beyond the
  request logs.

## Security

Secrets (the app's Intervals.icu client secret and your tokens) are kept out of
the public code and out of anything sent to your browser or assistant. If the
person running the server suspects a breach of your data or the app's
credentials, they will rotate the affected credentials, tell Intervals.icu
within 24 hours where possible, and tell affected users.

## Contact

Contact the person who invited you, or open an issue on the
[GitHub repository](https://github.com/krazykev300/intervals-icu-mcp/issues).
Do not put personal or health details in a public issue.

## Changes

If this policy changes, the new version will be published at this address with
a new effective date, and current users will be told directly.
