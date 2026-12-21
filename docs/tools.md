# Tool, Resource, and Prompt Reference

Complete inventory of everything the Intervals.icu MCP server exposes: up to 66 tools across 11 categories, 6 MCP Resources, and 10 MCP Prompts in the coaching profile (18 in `full`).

## Delete Safety Mode

Destructive tools are gated by the optional `INTERVALS_ICU_DELETE_MODE` env var. The gate sits **outside the model's reach** — tools that aren't registered cannot be invoked by any prompt or parameter.

| Mode | Registered tools | Events | Activities | Gear | Sport settings | Custom items |
|---|---|---|---|---|---|---|
| `safe` (default) | 63 | tomorrow or later | ✗ | ✓ | ✗ | ✗ |
| `full` | 66 | any date | ✓ | ✓ | ✓ | ✓ |
| `none` | 60 | ✗ | ✗ | ✗ | ✗ | ✗ |

Counts in this table assume `INTERVALS_ICU_TOOL_PROFILE=full`. The default `coaching` profile is a subset (36 tools in `safe` delete mode); see [Tool Profile](#tool-profile).

In `safe` mode, `icu_delete_event` and `icu_bulk_delete_events` return a uniform envelope showing what was deleted and what was skipped:

```json
{
  "deleted": [124],
  "deleted_count": 1,
  "skipped": [
    {
      "id": 123,
      "reason": "past_event",
      "start_date_local": "2026-04-15",
      "hint": "Past events (today and earlier) require INTERVALS_ICU_DELETE_MODE=full."
    }
  ],
  "skipped_count": 1
}
```

Set the mode in your client config alongside the credentials:

```json
"env": {
  "INTERVALS_ICU_API_KEY": "your-api-key-here",
  "INTERVALS_ICU_ATHLETE_ID": "i123456",
  "INTERVALS_ICU_DELETE_MODE": "safe"
}
```

**Events vs. activities — two separate records:** An event is a calendar entry (planned workout, race, note). An activity is a recorded workout synced from a device or uploaded manually. Completing a workout links the activity to the event, but both records remain independent — deleting one leaves the other intact. Deleting an event removes the plan from your calendar; the recorded data survives. Deleting an activity permanently removes the training data; the event remains on the calendar (reverting to an unexecuted plan). This is why `icu_delete_activity` is `full`-only: it destroys recorded training data with no recovery path. Event deletion is available in `safe` mode (future events only) because removing an unexecuted plan is low-stakes.

**Why today is treated as past:** Safe mode only deletes events dated *strictly after today* in the server's local timezone. The one-day buffer absorbs server-vs-athlete TZ skew. If you run the server in Docker (defaults to UTC) and live in a different timezone, set the container's `TZ` env var to match your athlete profile (e.g., `TZ=Europe/Berlin`) so "today" lines up.

**Why sport settings and custom items are full-only:** Sport-settings deletion shifts retroactive chart math (current FTP/zones drive past activity calculations on Intervals.icu, so deleting them re-renders historical training load). Custom items can be data-bearing fields whose values are stored across activities. Neither is recoverable by re-creating the deleted record.

## Tool Profile

A second registration gate, also outside the model's reach:
`INTERVALS_ICU_TOOL_PROFILE`.

| Profile | Default on this fork | What registers |
|---|---|---|
| `coaching` | yes | 36 tools (`DELETE_MODE=safe`): calendar CRUD, fitness, `icu_get_athlete_state`, `icu_get_coaching_guide`, ATP **read**, sport-settings **read**, curves, wellness, activity reads, streams, intervals, best efforts, histograms, workout library. `icu_delete_event` still follows delete mode. |
| `full` | set `INTERVALS_ICU_TOOL_PROFILE=full` | Upstream catalog (63 / 66 / 60 with delete mode), including gear, custom items, activity messages, sport-settings writes, downloads. |

`coaching` includes: `icu_get_calendar_events`, `icu_get_upcoming_workouts`, `icu_get_event`, `icu_create_event`, `icu_update_event`, `icu_delete_event`, `icu_bulk_create_events`, `icu_duplicate_events`, `icu_log_session`, `icu_preview_workout`, `icu_get_annual_training_plan`, `icu_get_athlete_profile`, `icu_get_fitness_summary`, `icu_get_fitness_chart`, `icu_get_athlete_state`, `icu_get_coaching_guide`, `icu_get_sport_settings`, `icu_get_power_curves`, `icu_get_hr_curves`, `icu_get_pace_curves`, `icu_get_wellness_data`, `icu_get_wellness_for_date`, `icu_update_wellness`, `icu_get_recent_activities`, `icu_get_activities_by_date`, `icu_get_activity_details`, `icu_search_activities`, `icu_get_activity_intervals`, `icu_get_best_efforts`, `icu_get_activity_streams`, `icu_get_power_histogram`, `icu_get_hr_histogram`, `icu_get_pace_histogram`, `icu_get_gap_histogram`, `icu_get_workout_library`, `icu_get_workouts_in_folder`.

The allow-list is `COACHING_TOOLS` in [`tool_profile.py`](../src/intervals_icu_mcp/tool_profile.py). New tools stay out of coaching until added there.

## Tools

### Coaching and following other athletes

Athlete-scoped tools take an optional `athlete_id`. Omit it and the tool operates on
`INTERVALS_ICU_ATHLETE_ID` from your config; pass it to target another athlete your
account can reach (e.g. `athlete_id: "i999888"`). You use **your own** API key — never
theirs. The API rejects IDs you can't access with HTTP 403.

Use **`icu_list_athletes`** to discover valid ids. It returns everyone this account can
reach, each with an `access` level (`self`, `coach`, `follower`, `none`) and a
`can_write` flag, so you can tell up front whether a write will be permitted.

Access comes from a relationship, not an account type — any Intervals.icu account can
coach. The two relationships differ:

| Relationship | Access |
| --- | --- |
| **Following** | read only |
| **Coaching** | read + write (activities, calendar, FTP and training settings) |

Both are established by request and acceptance, so an athlete must accept your coaching
request before writes succeed. Whether coaches can write *every* athlete-scoped resource
(gear and wellness in particular) is not documented upstream — those tools accept
`athlete_id` and forward it, and the API is the authority on whether the write is allowed.

Tools scoped by `activity_id` (activity details, streams, intervals, histograms,
messages) take no `athlete_id` — an activity ID is globally unique and already
identifies its owner.

Note that `athlete_id` applies to the tools only. The `intervals-icu://athlete/profile`
resource takes no arguments and always reflects the configured default athlete.

### Activities (13 tools)

| Tool                     | Description                                       |
| ------------------------ | ------------------------------------------------- |
| `icu_get_recent_activities`  | List recent activities with summary metrics       |
| `icu_get_activities_by_date` | List activities in an explicit date window (oldest..newest) |
| `icu_get_activity_details`   | Get comprehensive details for a specific activity |
| `icu_search_activities`      | Search activities by name or tag                  |
| `icu_search_activities_full` | Search activities with full details               |
| `icu_get_activities_around`  | Get activities before and after a specific one    |
| `icu_update_activity`        | Update activity name, description, or metadata    |
| `icu_delete_activity`        | Delete an activity *(only registered when `INTERVALS_ICU_DELETE_MODE=full`)* |
| `icu_download_activity_file` | Download original activity file                   |
| `icu_download_fit_file`      | Download activity as FIT file                     |
| `icu_download_gpx_file`      | Download activity as GPX file                     |
| `icu_bulk_create_manual_activities` | Create multiple manual activities with upsert on external_id |
| `icu_update_activity_streams` | Update raw timeseries streams for an activity (JSON or CSV) |

### Activity Analysis (8 tools)

| Tool                     | Description                                                   |
| ------------------------ | ------------------------------------------------------------- |
| `icu_get_activity_streams`   | Get time-series data (power, HR, cadence, altitude, GPS)      |
| `icu_get_activity_intervals` | Get structured workout intervals with targets and performance |
| `icu_get_best_efforts`       | Find peak performances across all durations in an activity    |
| `icu_search_intervals`       | Find similar intervals across activity history                |
| `icu_get_power_histogram`    | Get power distribution histogram for an activity              |
| `icu_get_hr_histogram`       | Get heart rate distribution histogram for an activity         |
| `icu_get_pace_histogram`     | Get pace distribution histogram for an activity               |
| `icu_get_gap_histogram`      | Get grade-adjusted pace histogram for an activity             |

### Activity Messages (2 tools)

The threaded notes/comments shown under an activity — the user's own training notes, comments from followers, or coach feedback.

| Tool                       | Description                                                |
| -------------------------- | ---------------------------------------------------------- |
| `icu_get_activity_messages`    | Read notes/comments/coach feedback on a specific activity  |
| `icu_add_activity_message`     | Post a note or comment on a specific activity              |

### Athlete (6 tools)

| Tool                  | Description                                                     |
| --------------------- | --------------------------------------------------------------- |
| `icu_list_athletes` | List athletes this account can access (self, followed, coached) with each one's access level — use to resolve a name to an `athlete_id` |
| `icu_get_athlete_profile` | Get athlete profile, fitness metrics, and outdoor/indoor FTP   |
| `icu_get_fitness_summary` | Get detailed CTL/ATL/TSB analysis with training recommendations |
| `icu_get_fitness_chart` | Get PMC time-series (CTL/ATL/TSB) over a date window, including future projections from planned workouts |
| `icu_get_athlete_state` | COMPOSITE grounding read — fitness trajectory, empirical TSB tolerance, power keys, races, observed load, phase, gaps. Call first in any training conversation. Returns the athlete-timezone date and weekday and `analysis.coach_brief` (phase, distribution, ramp tier, next-week load target, today's call, next actions, follow-up questions, up to two ranked flags, away days, an active `Focus:` note, this and next week's `Week:` notes, `sync_errors` for planned sessions that failed to reach a device, and `weather`: the forecast city and planned outdoor sessions flagged by the forecast) and `analysis.ftp_check` (one keep / raise / lower FTP verdict). Pass `horizon_days=365` for a season plan. |
| `icu_get_coaching_guide` | Playbook, methodology, workout syntax and event categories as a tool result, for chat clients where the model cannot open MCP resources. Call once per conversation after `icu_get_athlete_state`. |

### Wellness (3 tools)

| Tool                    | Description                                                         |
| ----------------------- | ------------------------------------------------------------------- |
| `icu_get_wellness_data`     | Get recent wellness metrics with trends (HRV, sleep, mood, fatigue) |
| `icu_get_wellness_for_date` | Get complete wellness data for a specific date                      |
| `icu_update_wellness`       | Update or create wellness data for a date                           |

### Events / Calendar (13 tools)

| Tool                    | Description                                                |
| ----------------------- | ---------------------------------------------------------- |
| `icu_get_calendar_events`   | Get planned events and workouts from calendar              |
| `icu_get_upcoming_workouts` | Get upcoming planned workouts only                         |
| `icu_get_annual_training_plan` | Read ATP periodization — weekly TSS targets, phases, ATP week notes (`week_note`; default: 365 days ahead; narrow with `days_ahead`/`days_back` for a specific month) |
| `icu_get_event`             | Get details for a specific event                           |
| `icu_preview_workout`       | Dry-run parse of a workout description (steps, duration, warnings) — no calendar write |
| `icu_create_event`          | Create new calendar events (workouts, races, notes, goals). Session layout (`purpose`, `fallback`, `carbs_per_hour`, `role`, `tags`, `indoor`, `external_id`) and availability (`max_training_seconds`, `can_train_sports`) |
| `icu_update_event`          | Modify existing calendar events (optional `category`) |
| `icu_delete_event`          | Remove an event from the calendar *(safe mode: future events only; envelope returns `deleted` / `skipped`)* |
| `icu_bulk_create_events`    | Create multiple events in a single operation               |
| `icu_bulk_delete_events`    | Delete multiple events in a single operation *(safe mode partitions into `deleted` / `skipped`)* |
| `icu_duplicate_events`      | Duplicate one or more events with configurable copies and spacing |
| `icu_log_session`           | Log a session (RPE, notes, `kg_lifted`) and pair it to its planned event: written onto the day's watch recording; on a Strava day (not editable via the API) onto the plan; else a manual activity; re-run after a late upload |
| `icu_apply_training_plan` | Apply an entire training plan (workout folder) onto the calendar |

### Performance / Curves (3 tools)

| Tool               | Description                                              |
| ------------------ | -------------------------------------------------------- |
| `icu_get_power_curves` | Analyze power curves with FTP estimation and power zones |
| `icu_get_hr_curves`    | Analyze heart rate curves with HR zones                  |
| `icu_get_pace_curves`  | Best pace at standard distances, optional GAP            |

### Workout Library (2 tools)

| Tool                     | Description                               |
| ------------------------ | ----------------------------------------- |
| `icu_get_workout_library`    | Browse workout folders and training plans |
| `icu_get_workouts_in_folder` | View all workouts in a specific folder    |

### Gear Management (6 tools)

| Tool                   | Description                                |
| ---------------------- | ------------------------------------------ |
| `icu_get_gear_list`        | Get all gear items with usage and status   |
| `icu_create_gear`          | Add new gear to tracking                   |
| `icu_update_gear`          | Update gear details, mileage, or status    |
| `icu_delete_gear`          | Remove gear from tracking                  |
| `icu_create_gear_reminder` | Create maintenance reminders for gear      |
| `icu_update_gear_reminder` | Update existing gear maintenance reminders |

### Sport Settings (5 tools)

| Tool                    | Description                                             |
| ----------------------- | ------------------------------------------------------- |
| `icu_get_sport_settings`    | Get per-sport thresholds plus configured power/HR/pace zones |
| `icu_update_sport_settings` | Update outdoor/indoor FTP, FTHR, or pace/swim thresholds |
| `icu_apply_sport_settings`  | Recompute historical activity metrics from current sport settings |
| `icu_create_sport_settings` | Create new sport-specific settings                      |
| `icu_delete_sport_settings` | Delete sport-specific settings *(only registered when `INTERVALS_ICU_DELETE_MODE=full`; deletion shifts retroactive chart math)* |

### Custom Items (5 tools)

The user's personal additions to their account: custom charts on dashboards, custom data fields on wellness/activities/intervals, custom power/HR/pace zone configurations, custom activity panels, and custom computed streams. The Intervals.icu API umbrella name is "custom items".

| Tool                    | Description                                                                |
| ----------------------- | -------------------------------------------------------------------------- |
| `icu_get_custom_items`      | List the user's custom additions (charts, fields, zones, panels, etc.)     |
| `icu_get_custom_item`       | Fetch the full configuration of one custom addition by ID                  |
| `icu_create_custom_item`    | Add a new custom chart, field, zones config, or dashboard panel            |
| `icu_update_custom_item`    | Modify an existing custom addition (rename, reconfigure, change visibility)|
| `icu_delete_custom_item`    | Permanently remove a custom addition *(only registered when `INTERVALS_ICU_DELETE_MODE=full`; data-bearing field types may cascade)* |

## MCP Resources

Resources provide ongoing context to the LLM without requiring explicit tool calls.

| Resource                              | Description                                                              |
| ------------------------------------- | ------------------------------------------------------------------------ |
| `intervals-icu://athlete/profile`     | Complete athlete profile with current fitness metrics and sport settings |
| `intervals-icu://workout-syntax`      | Structured workout syntax reference for generating valid Intervals.icu workouts (cycling, running, swimming) |
| `intervals-icu://event-categories`    | Calendar event category enum (WORKOUT, RACE_A/B/C, HOLIDAY, …), training_availability values, legacy aliases, and use-case guidance for create_event / update_event / bulk_create_events |
| `intervals-icu://coaching-playbook`   | Coaching skill: log a race, compare fitness, write weeks around immovable sessions, add off-season strength. Same text as FastMCP server instructions + `coach_with_goals` |
| `intervals-icu://methodology`         | Versioned coaching parameters (distribution, taper, ramp, derived phase, readiness). Read after `icu_get_athlete_state`. |
| `intervals-icu://custom-item-schemas` | Per-item_type `content` schema for create_custom_item / update_custom_item — INPUT_FIELD/ACTIVITY_FIELD/INTERVAL_FIELD constraints with worked examples; chart/panel/zones/stream guidance |

## MCP Prompts

Prompts are entry points a client can list (prompt suggestions in Claude). The
`coaching` profile registers the ten an athlete uses; `full` adds upstream's
analysis prompts. The gate is `COACHING_PROMPTS` in `tool_profile.py`.

### Coaching profile (10)

Each named routine tells the model to read `icu_get_athlete_state`, load the
playbook with `icu_get_coaching_guide`, and run one routine from it. Saying
the same thing in plain language runs the same routine.

| Prompt | Arguments | What it does |
| --- | --- | --- |
| `get_started` | — | Onboarding: consent, a data audit from Intervals, one interview question per turn, then a first week written on a yes |
| `morning_check` | — | Today's session, why, the rest of the week, at most two flags |
| `review_my_week` | — | Planned against done, what the week achieved, one change for next week |
| `plan_next_week` | — | Monday-to-Sunday table inside the load target; written on a yes |
| `race_week` | — | The days into the race, openers, fuelling and pacing |
| `after_the_race` | — | Short debrief, clear leftover peak sessions, plan recovery |
| `im_sick` | `what` | Illness and injury protocol: block the days, replace sessions with rest, plan the return |
| `i_have_45_minutes` | `minutes`, `location` | The best single session for the time available today |
| `coach_with_goals` | — | The whole playbook (also server instructions + `intervals-icu://coaching-playbook`): race → fitness → calendar. Goals MCP is WHY; dates stay here |
| `verify_setup` | — | Walks the core tools against your account and reports failures |

### Added by the `full` profile (8)

| Prompt | Description |
| --- | --- |
| `analyze_recent_training` | Training analysis over a specified period |
| `performance_analysis` | Power/HR/pace curve analysis with zones |
| `activity_deep_dive` | One activity with streams, intervals, best efforts |
| `recovery_check` | Recovery assessment with wellness trends and training load |
| `training_plan_review` | Upcoming plan evaluation with workout library |
| `plan_training_week` | Weekly plan creation based on current fitness |
| `generate_workout` | Structured workout with sport, type, and duration parameters |
| `verify_multi_athlete` | Checks that `athlete_id` routes to another athlete |
