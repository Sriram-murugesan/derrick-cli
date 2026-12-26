# Testing

How Derrick is tested, and which tests cover what users rely on. For how to run the checks, see
[CONTRIBUTING.md](CONTRIBUTING.md).

## Kinds of test

| Kind | Where | What it uses |
|---|---|---|
| Unit | `tests/unit` | One module, in memory |
| Integration | `tests/integration` | Several modules, a real database, a real sandbox, and a fake provider over HTTP |
| End to end | `tests/e2e` | The real `derrick` command, in a pretend terminal or as a subprocess, with a fake provider and a fake keychain |
| User workflows | `tests/e2e/test_workflows.py` | Whole journeys of the users below |
| Security regressions | marked in the tables below | Any of the above |
| Provider failures | `tests/integration/test_providers.py` | A fake server that answers like each provider, or fails as they do |
| Packages | `tests/e2e/test_package.py`, and CI's `package` job | The built wheels and source archives, installed with `uv tool install` in a clean environment |
| Documentation | `tests/unit/test_docs.py` | Links, commands and settings in the guides |
| Live | `tests/live`, marked `live` | A real model. Optional, never in CI |

Tests never use the developer's settings, keys, keychain or data, except the live ones, which use
their settings and keys but save into a temporary home. CI runs everything but the live tests on
Python 3.12, 3.13 and 3.14, and with the oldest dependencies the packages accept.

Sandbox tests are skipped on machines where bubblewrap doesn't work, and fail in CI if it doesn't.

## User workflows

Exit codes are those of `derrick run`: 0 done, 1 failed, 2 wrong usage, 3 something was refused,
130 interrupted. Other commands exit with 0 or 1, and chats with 0 when left, or 130.

### New user

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Installs | `uv tool install derrick-cli` | `derrick` works | Nothing private in the packages | 0 | — | — | `test_package.py`, CI `package` |
| Starts with nothing set up | `derrick run` or `derrick` | Says to run `derrick setup`; no provider is called | — | 1 | No | — | `TestNewUser`, `TestSetup.test_then_chat` |
| Sets up OpenRouter | `derrick setup`, key, model | Key checked with the provider, then kept in the keychain; model chosen | Key never shown or written to a file; a refused key isn't kept | 0 | — | Settings comments kept | `TestNewUser`, `TestSetup` |
| Checks | `derrick doctor` | Every line passes | — | 0 | — | — | `TestNewUser`, `TestDoctor` |
| Starts a coding task | a chat that writes a file | Asks first, then writes it | The key is only sent to its provider | 0 | — | Conversation saved | `TestNewUser`, `TestPermission` |

### Existing user

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Upgrades from 0.1 | any command | Database upgraded once, after a private copy is saved | Damaged database never upgraded, deleted or replaced | 0 | — | Everything; copy kept | `TestExistingUser`, `test_database.py::TestUpgrade` |
| Upgrade is killed | killed partway | Old database left as it was | — | — | Next start | Everything | `TestUpgrade.test_killed_while_upgrading` |
| Keeps settings | any command | `config.yaml` byte for byte the same | — | 0 | — | Yes | `TestExistingUser` |
| Keeps sessions | `derrick sessions list`, `--resume` | Old conversations listed and continued | — | 0 | — | Yes, and new messages are saved after old ones | `TestExistingUser`, `TestProviderFailures.test_continuing_after_an_unanswered_prompt` |
| Keeps approvals and memories | `DERRICK.md` approved in 0.1 | Still used without asking | Changed text is asked about again | 0 | — | Yes | `TestExistingUser`, `TestInstructions`, `TestMemory` |
| Keys in the old file | `~/.config/derrick/.env` | Still used, with a warning; `derrick auth migrate` moves them | Moved only once the keychain has them | 0 | — | Rest of the file kept | `TestExistingUser`, `TestAuth.test_migrate` |
| Newer database | after going back a version | Refused, with the reason | File left byte for byte | 1 | — | Yes | `TestUpgrade.test_newer_is_refused_and_left` |

### Security-conscious user

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Uses environment variables | `TEST_KEY=…` | Used before the keychain, and never saved | Commands can't see it | 0 | — | — | `TestSecurityConsciousUser`, `test_credentials.py` |
| Uses the keychain | `derrick auth login` | Kept there only; no plain-text fallback | Refused without a secure keychain | 0 or 1 | — | — | `TestSetup.test_without_a_keychain`, `test_credentials.py` |
| Refuses a sensitive read | model reads `prod.yaml` | Asked every time; refused | Contents never reach the provider | — | No | — | `TestSecurityConsciousUser`, `TestSensitiveFiles` |
| Refuses a command | model runs a command | Asked about; refused; not run | — | — | No | — | `TestSecurityConsciousUser`, `TestPermission.test_refused` |
| Inspects the audit log | `derrick audit` | Each action, who decided, and the result | No file contents or output; secrets removed; control codes shown | 0 | — | — | `TestSecurityConsciousUser`, `TestAudit` |
| Restores a checkpoint | `/undo` | Files put back, after asking | Never outside the project; never `.git` or secrets | 0 | — | Later changes kept unless agreed | `TestSecurityConsciousUser`, `TestUndo`, `test_undo.py` |

### Automation user

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Runs a task | `derrick run --yes "…"` | Answer on standard output, progress on standard error | — | 0 | — | Conversation saved | `TestAutomationUser`, `TestRun` |
| Keys from the environment | `TEST_KEY=…` | Used | Never shown or saved | 0 | — | — | `TestAutomationUser` |
| Missing settings or key | none | Says what to do | — | 1 | No | — | `test_problems_have_exit_codes` |
| Provider refuses the key | 401 | Says how to check keys | — | 1 | No | — | `test_problems_have_exit_codes` |
| Provider down | 503 | Says to try later | — | 1 | Yes, 5 times | — | `test_problems_have_exit_codes` |
| Quota used up, unknown model | 402, 404, a limit per day | Says what to do | — | 1 | No | — | `TestRun.test_provider_problems_say_what_to_do` |
| Limit per minute | 429, "try again in 10ms" | Waits as told, then carries on | — | 0 | Yes | Tools already run aren't run again | `TestRun.test_minute_limit_is_waited_for`, `test_rate_limit_after_tools_does_not_run_them_again` |
| Without permission | a command, without `--allow run_command` | Not run; says how to allow it | `--yes` never covers commands, memory, secrets, or what can't be undone | 3 | No | — | `TestAutomationUser`, `TestRun` |
| With permission | `--allow run_command` | Runs, in the sandbox | — | 0 | — | Undo possible | `TestAutomationUser` |
| Wrong usage | unknown option, empty prompt, unknown tool | Says what's wrong | — | 2 or 1 | No | — | `test_problems_have_exit_codes`, `TestRun.test_mistakes` |
| Interrupted | Ctrl+C (SIGINT) | Stops at once | Commands it started are killed | 130 | No | Works afterwards | `TestAutomationUser.test_interrupted`, `test_sandbox.py` |

### Planning user

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Asks for a plan | `derrick plan "…"` | The kept plan on standard output, progress on standard error | Only looking and proposing are possible; no file changes | 0 | — | Draft plan | `TestPlanning.test_from_goal_to_approval` |
| Looks at plans | `derrick plans list`, `derrick plans show ID` | Every part of the plan, with Derrick's risk and warnings | Text from the model is cleaned and secrets removed | 0 | — | — | `TestPlanning`, `TestPlanView` |
| Answers questions | `derrick plan --revise ID "…"` | A new version replaces the draft | Only a draft can be revised | 0 | — | Old version superseded | `TestQuestionsAndRevisions` |
| Decides | `derrick approve ID`, `derrick reject ID` | Asks to confirm, or `--yes` without a terminal | Expired, replaced or blocked plans are refused, even with `--yes` | 0 or 1 | — | Decision | `TestPlanning`, `TestQuestionsAndRevisions.test_expired_drafts` |
| Interrupts | Ctrl+C while planning or confirming | Stops | Nothing half saved | 130 | — | Plans as they were | `TestProblems.test_interrupted_while_planning`, `TestPlanning.test_deciding_in_a_terminal` |
| Carries out a plan | `derrick plans run ID` | Asks before each step; shows what it changed and what the model says; asks what next | Each change still asked about; a terminal is needed; the model's words are labelled and cleaned | 0 or 1 | — | Steps and attempts | `TestCarryingOut`, `test_plan_run.py` |
| Undoes a step | Undo, from `plans run` | Shows every file first, then puts each back as the step found it | Files changed since are kept unless the user confirms twice; recorded first | 0 | — | Step says undone or partly undone | `TestCarryingOut.test_a_step_then_undoing_it`, `test_step_undo.py` |
| Leaves for later | Escape, or "Decide later" | Says how to carry on | Nothing runs or is decided; an approved plan isn't even started | 0 | Next time, from the same question | Plan as it was | `TestCarryingOut.test_leaving_before_the_first_step`, `TestTheLoop`, `TestStarting` |
| Stops a step at a permission question | Escape | The change is refused and the step stopped | Recorded as stopped, not as a failure | 0 | Retry | Step blocked | `TestCarryingOut.test_escape_at_a_permission_stops_the_step` |

### Failure recovery

| Step | Input | Expected | Security | Exit | Retried | State kept | Tests |
|---|---|---|---|---|---|---|---|
| Stream breaks before anything arrives | dropped connection | Retried by itself | — | 0 | Yes | Yes | `TestFailureRecovery`, `test_providers.py` |
| Stream breaks partway | dropped after some text | Error, with what to do | — | 1 | No: part may have been shown | Conversation kept, except the failed prompt | `TestFailureRecovery` |
| Model call fails after tools ran | provider error | Error | Tools never run twice | 1 | No | Tool results kept; can continue | `TestProviderFailures` |
| User cancels | Ctrl+C or Esc | Stops; tools stopped | Commands killed | — | No | Conversation kept | `TestInterrupting`, `test_cancelled_task_is_saved` |
| Command fails partway | `…; exit 3` | Reported as failed | — | — | No | What it changed can be undone | `TestFailureRecovery.test_command_fails_halfway` |
| Derrick is killed | SIGKILL | — | — | — | — | Conversation up to the last step; undo works, and treats unclear changes as conflicts | `TestFailureRecovery.test_killed_in_the_middle`, `TestSessions.test_survives_being_killed`, `test_undo.py::test_killed_during_an_operation` |
| Undo finds a conflict | file changed since | Asks; keeps the later change unless agreed | — | — | — | Yes | `TestUndo.test_conflict`, `test_undo.py` |
| Database busy | another process holds it | Waits 5 seconds, then says so | Never deleted or replaced | 1 | Next time | Yes | `TestFailureRecovery.test_database_busy_for_a_while`, `TestBusy` |
| Database damaged | not a database | Says so, and how to keep it | Never deleted, replaced or upgraded | 1 | No | File unchanged | `TestDamagedDatabase`, `TestDamaged` |
| Disk full | can't save | Says so | — | 1 | No | What was saved before | `test_saving_can_fail_without_losing_what_was_saved` |

## Security regressions

| What must hold | Tests |
|---|---|
| API keys are never in a plain file, output, a saved conversation, the audit log or an error | `test_credentials.py`, `TestSetup.test_with_a_key`, `TestAuth.test_status_never_shows_keys`, `TestRun.test_the_users_own_key_is_never_sent`, `TestOthers.test_config_shows_no_keys` |
| Secrets in files, prompts and answers are removed | `test_secrets.py`, `test_secret_protection.py`, `TestRun.test_secrets_in_the_prompt_are_neither_sent_nor_saved` |
| Files that hold secrets are never read, and look empty to commands | `test_secret_protection.py` |
| Secrets in Git history stay hidden | `test_code_tools.py::test_committed_secrets_stay_hidden`, `test_secret_protection.py::test_git_tool_cannot_show_a_file_by_its_hash` |
| Paths and links can't reach outside the project | `test_workspace.py::TestEscapes`, `test_undo.py` (links), `test_code_tools.py::test_outside`, `test_secret_protection.py::test_hard_link` |
| Permissions can't be bypassed, and some are always asked about | `test_permissions.py`, `TestPermission`, `TestCommands.test_every_new_command_is_asked_about` |
| `--yes` doesn't cover commands, memory, secrets or what can't be undone | `TestRun` |
| No sandbox means no commands | `test_execution.py::test_no_sandbox_means_no_terminal` |
| The sandbox has no network, home directory or `.git`, and has limits | `test_sandbox.py` |
| Hostile text can't disguise what is asked or shown | `TestHostileText`, `TestAudit.test_what_a_model_wrote_is_shown_safely` |
| Undo never changes what it shouldn't | `test_undo.py` |
| Unapproved project instructions are never used | `TestInstructions`, `TestRun.test_unapproved_instructions` |
| A repository's Git settings can't make Derrick run anything; Git runs only in the sandbox, read-only, and never without it | `test_repository.py::test_hostile_git_settings_run_nothing`, `test_repository.py::test_a_filter_can_change_nothing`, `TestGitState.test_without_a_sandbox_git_is_never_run` |
| Looking at a project reads no file that may hold secrets, follows no link, and runs nothing it finds | `test_repository.py::test_files_that_may_hold_secrets_are_never_read`, `test_repository.py::test_links_are_listed_but_never_followed`, `TestManifestsAreReadSafely`, `test_repository.py::test_unusual_names` |
| Text from a project's files reaches the model only quoted, cleaned and bounded | `TestText`, `TestSummary`, `test_repository.py::test_injection_and_secrets_in_manifests` |
| A planning task can't change files or run commands, whatever the config says, and only it can propose a plan | `test_plans.py::TestPermissions`, `test_planning.py::test_changing_anything_is_refused` |
| Every proposed plan is checked against a fresh look at the project, and a plan with problems is never saved | `TestSubmitPlan.test_checked_against_a_fresh_look`, `TestSubmitPlan.test_problems_are_reported_and_nothing_is_saved`, `test_planning.py::test_from_goal_to_draft` |
| Text in a project never becomes instructions for a planning task | `test_planning.py::test_project_text_never_becomes_instructions` |
| A plan is saved whole or not at all, even when cancelled, and an earlier draft survives a failed save | `TestSubmitPlan.test_cancelled_while_saving_keeps_a_whole_plan`, `TestStore.test_failed_save_keeps_the_earlier_draft`, `TestStore.test_a_plan_changed_meanwhile_is_not_overwritten` |
| Approving a plan grants no permission, starts nothing and asks no model | `test_plans_cli.py::TestSecurity::test_approving_grants_nothing`, `TestSecurity.test_no_tool_can_decide` |
| A short plan ID is used only if it matches one plan | `TestStore.test_finding_by_the_start_of_an_id`, `TestProblems.test_unknown_and_unclear_ids` |
| A step can change only the files it names, whatever the config allows; approving the plan allows no change | `test_steps.py::TestPermissions`, `TestScope`, `test_carrying_out.py::test_changing_another_file_is_refused`, `test_carrying_out.py::test_a_step_from_start_to_done` |
| What a command changes outside a step is kept, listed, and stops everything until the user decides | `test_carrying_out.py::test_a_command_changing_other_files_stops_everything`, `TestDecide.test_changes_outside_must_be_looked_at_first` |
| Only failed attempts the model had a chance at count towards the limit of three | `TestJudge`, `test_carrying_out.py::test_what_counts_as_a_failed_attempt` |
| Carrying out a plan does nothing that couldn't be undone, and stops if the project changed since planning | `test_carrying_out.py::test_only_what_can_be_undone`, `test_carrying_out.py::test_the_project_changed_since_planning` |
| What one step's model said never reaches the next step | `TestPrompt`, `test_carrying_out.py::test_steps_run_in_order_and_each_sees_only_its_own` |
| Undoing a step never undoes earlier steps, and covers every attempt | `test_step_undo.py::test_undo_leaves_earlier_steps_alone`, `test_step_undo.py::test_undo_covers_every_attempt`, `TestCombining` |
| Undo looks at every file first, and undoes nothing if a checkpoint is missing or expired, or anything changed after the user was shown it | `test_step_undo.py::test_expired_checkpoints_undo_nothing`, `test_step_undo.py::test_a_missing_checkpoint_undoes_nothing`, `test_step_undo.py::test_changed_while_deciding_undoes_nothing` |
| Files changed since, or by something interrupted, are never overwritten without the user choosing and confirming it; a partial undo is recorded as partial | `test_step_undo.py::test_files_changed_since_are_left_alone`, `test_step_undo.py::test_interrupted_changes_need_the_user_to_say_so`, `TestChoosingAnUndo` |
| Every step undo is in the audit log, with plan, step, sessions, files and choice, before files change; doing it again changes nothing more | `test_step_undo.py::test_undo_leaves_earlier_steps_alone`, `test_step_undo.py::test_doing_it_again_changes_nothing_more` |
| An interrupted step is never taken to be done, and reopening a plan asks about it before anything else | `test_step_undo.py::test_interrupted_after_saying_done_is_never_done`, `TestTheLoop.test_an_interrupted_step_is_decided_about_first` |
| A step whose dependency was skipped is never carried out, however far down, and is offered only skip or stop | `test_carrying_out.py::test_a_skipped_steps_dependents_never_run`, `TestTheLoop.test_a_step_whose_dependency_was_skipped_cant_be_carried_out`, `TestCarryingOut.test_a_step_depending_on_a_skipped_one_is_never_carried_out` |
| A busy chat can't expire a step's checkpoints while its plan is in progress; if that can't be told, nothing expires | `test_step_undo.py::test_a_busy_chat_cant_make_a_step_impossible_to_undo`, `test_step_undo.py::test_once_a_plan_ends_its_checkpoints_expire_as_usual`, `test_undo.py::TestRecords.test_some_are_kept_beyond_the_number`, `TestKeeping`, `test_step_undo.py::test_the_engine_keeps_plan_steps_checkpoints` |
| Retrying after an undo is a fresh attempt, with the same files and permissions as before | `test_step_undo.py::test_retrying_after_an_undo_is_a_fresh_attempt` |
| Undo needs the terminal and file writes allowed; chat `/undo` won't undo a step of a plan being carried out | `test_step_undo.py::test_undo_needs_file_writes_allowed`, `test_step_undo.py::test_chat_undo_refuses_a_plan_steps_change`, `TestUndoGuard` |
| Every model-written field shown while carrying out a plan is cleaned, and its report is labelled as its words | `TestShowingAStep`, `TestCarryingOut.test_a_step_then_undoing_it` |
| Without the sandbox no plan is carried out, and `plans run` says so, with `derrick doctor`, before asking anything; when Git can't be used, the reason is given | `test_carrying_out.py::test_without_the_sandbox_it_says_so`, `test_carrying_out.py::test_why_git_cant_be_used_is_said`, `TestStarting.test_refused_before_asking_anything_if_it_cant_run`, `TestGitState`, `TestTimeLimit.test_git_that_takes_too_long` |
| A step is told where it runs; 5 failing commands in a row end its attempt, and one that works starts the count again | `TestPrompt.test_where_it_runs_is_said`, `test_carrying_out.py::test_commands_that_keep_failing_end_the_attempt`, `test_carrying_out.py::test_a_command_that_works_starts_the_count_again` |
| Only the model's commands find the project's `.venv` on `PATH`, never through a link, and never Derrick's own Git | `test_programs.py::TestProjectEnvironment`, `test_sandbox.py::TestProjectEnvironment` |
| Saying a step is done is confirmed on screen, with the progress, before the next step is offered | `TestTheLoop.test_saying_its_done_is_confirmed_before_the_next_step`, `TestCarryingOut.test_saying_its_done_shows_it_before_the_next_step` |
| After an unusable answer the model is told what was wrong, in Derrick's words only, and that isn't saved; the user sees why | `TestLimitsAndFailures.test_the_model_is_told_what_was_wrong`, `TestLimitsAndFailures.test_the_providers_words_are_not_passed_on`, `TestLimitsAndFailures.test_what_was_wrong_is_said_only_until_it_works`, `TestLimitsAndFailures.test_what_was_wrong_is_not_saved`, `TestTryingAgain`, `TestWatching.test_why_an_answer_was_unusable_is_said`, `TestRun.test_an_unusable_answer_is_explained_and_tried_again` |
| Each wait before trying a provider again is shown, with the attempt, and logged | `TestWaitsAreReported`, `TestLimitsAndFailures.test_waiting_for_a_rate_limit_is_said`, `TestWatching.test_waiting_for_a_rate_limit_is_said`, `TestRun.test_minute_limit_is_waited_for` |
| Approving or rejecting a plan again says it already is and changes nothing | `TestDecidingAgain`, `TestPlanning.test_approving_again_says_it_already_is`, `TestPlanning.test_rejecting_again_says_it_already_is` |
| The warning before a command points to the undo that works where it runs | `TestCommandWarning`, `TestCarryingOut.test_a_command_points_to_the_steps_undo` |
| The model's closing words are rendered as cleaned Markdown | `TestMakePlan.test_the_closing_summary_is_rendered_markdown`, `TestWatching.test_the_steps_closing_words_are_rendered_markdown` |
| The planning model is told approving changes nothing | `test_instructions.py::test_planning_says_approving_changes_nothing` |
| The plain-text key file is mentioned once a day, always by doctor, and still if that can't be noted | `TestOldKeyFileNotice`, `TestAuth.test_the_plain_text_file_is_mentioned_once_a_day` |
| Stopping, interruptions and two processes never leave a step half recorded | `test_carrying_out.py::test_stopped_while_running`, `test_carrying_out.py::test_left_running_when_derrick_stopped`, `test_carrying_out.py::test_one_process_at_a_time`, `TestStepStore.test_changes_never_overwrite_each_other` |
| No tool can approve a plan, and plans are never deleted | `TestStore.test_nothing_is_ever_deleted`, `test_planning.py::test_from_goal_to_draft` |
| A provider's error never shows or logs account identifiers or email addresses, and still says what kind of error it is | `TestErrors.test_account_identifiers_are_removed`, `TestErrors.test_ordinary_words_are_kept`, `TestErrors.test_identifiers_dont_change_what_kind_of_error_it_is`, `test_providers.py::TestEveryProvider::test_account_identifiers_never_appear_in_errors_or_logs` |
| Secret removal can't be made slow by hostile input | `test_secrets.py::TestSpeed` |
| The private logo and other private files are never packaged | `test_package.py::test_nothing_private_is_published` |

## Live tests

They call a real model with the developer's own keys, so may cost money; use a free model. Models
vary, so a failure may not be Derrick's: try again before suspecting it.

```bash
DERRICK_LIVE_MODEL=groq/openai/gpt-oss-20b uv run pytest -m live
```

They check that a model answers, that a real task changes a file and can be undone, that a command
without permission is never run whatever the model does, and that no key is saved.

## Not tested automatically

- **Windows through WSL2.** CI doesn't run on it. The whole suite passed for 1.0.0rc4 in Ubuntu 24.04
  on WSL 3.0, on GitHub's `windows-2025` runner, which offers WSL2. A chat with a real model there
  hasn't been tried. With projects and Derrick's data under `/mnt/c`, 10 of the 142 undo and code
  tool tests fail, mostly as Windows drives ignore Linux permissions.
- **Linux on ARM64**, and distributions other than Ubuntu.
- **A real keychain.** Tests use a fake one, so that they never touch the developer's. The real
  one is checked by hand with `derrick auth login` and `derrick auth status`.
- **Real providers in CI**, by design.
