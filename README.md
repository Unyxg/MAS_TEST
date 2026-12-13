# MAS-QA-Bridge

A PyQt6 desktop workbench for **manual testing of Windows applications with Azure DevOps Test Plans**. You can:

- browse **Plan → Suite → Test point** from Azure DevOps,
- run the test case **step by step**, marking each step Pass/Fail next to the application under test, which is **embedded in the same window**,
- capture **screenshots per step** and **GIF/MP4 recordings** of only the application's area,
- **publish** the result with step outcomes and attached evidence,
- **report bugs** that give developers what they need to reproduce them: the application version, the environment, numbered steps with the failing one marked, expected vs actual, and screenshots shown inline. Each bug is linked to the test case and the test run.

![Test runner](docs/ui_runner.png)

*After publishing: the run and bug links appear and the point's status updates in the explorer.*

![Published](docs/ui_published.png)

## Download the Windows app

The window title shows the **build id** (for example `build 56d0331`). It matches the commit of the workflow run you downloaded, so you can tell which version you are running.

Every push runs the **Windows build** workflow (`.github/workflows/windows-build.yml`) on a real Windows machine. It:

1. runs the unit tests,
2. runs a **smoke test**: it launches Notepad, places it in the dashboard (Align, Embed and Dock modes), captures a screenshot and a GIF, checks that the application stays above the dashboard and that a covered application is not captured, and runs it as administrator and as a different user,
3. builds `MAS-QA-Bridge.exe` with PyInstaller and runs its `--self-test`,
4. uploads the **`MAS-QA-Bridge-windows`** artifact.

To get the app: open GitHub → **Actions** → *Windows build* → the latest run → **Artifacts** → `MAS-QA-Bridge-windows` (a zip). Unzip it anywhere and run:

- `Run Demo.bat` to try it without Azure DevOps,
- `MAS-QA-Bridge.exe` for real work. Edit the `config.yaml` next to it first.
- `MAS-QA-Bridge.exe --self-test` writes `self_test.log`, which is useful if something doesn't start.

The .exe is not code-signed, so Windows SmartScreen may warn you the first time. Click *More info → Run anyway*.

## Quick look (no Azure DevOps needed)

```powershell
pip install -r requirements.txt
python main_window.py --demo
```

Demo mode uses sample ADO data (a plan, suites, test cases with shared steps) and a sample "Contoso Orders" app. Everything except launching a real `.exe` works, including publishing and bug creation, which are simulated. Demo mode runs on Linux and macOS as well.

## Setup (Windows, Python 3.10+)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
setx ADO_PAT "<personal-access-token>"      # then open a new terminal
python main_window.py
```

- The PAT needs these scopes: **Test Management: Read & write** and **Work Items: Read & write**. Work Items is used to read test steps and to create bugs.
- Click **Check ADO** in the header to confirm everything is reachable before you start.
- In `config.yaml`, set `ado.organization`, `ado.project` and, optionally, `ado.test_plan_id` (the plan to preselect) and `app.default_executable`.

## Workflow

1. **Browse… → ▶ Launch.** The application's window is placed over the centre panel (see [Embedding modes](#embedding-modes-header-drop-down)). *Pop out* returns it to the desktop, and *Re-embed* brings it back. A slow application gets up to a minute to show its window. If the placed window closes while the process the dashboard started keeps running (a login form, say), the dashboard follows that process's next window. It never takes over a copy you started yourself, or a window you popped out.
2. In the **Test Explorer**, pick a plan and a suite, then click a test point. The test case's steps load into the **Test Runner**. Shared steps are expanded.
3. For each step, click **✓** or **✗** (or press F5/F6). A step you could not execute is marked with **⊘**: *Blocked* (F8) or *Not run*. Blocked and Not run steps need a reason, and failed steps can describe the actual result; the box grows to several lines. Use **Step N** (Ctrl+G) or **Next unmarked** to move around a long test, and drag the handles between steps, evidence and result to give the steps more room.
   - Take a screenshot for the current step with **📷** or F7, and start or stop a recording with **● Record** or F9. Recordings are MP4 by default (GIF is about ten times larger and slower to save); saving shows a percentage.
   - **📄 Add file…** adds existing files, such as the application's `GeneralException.log`, as evidence for the current step. A copy is uploaded with the result.
   - Evidence must show the application. If another window covers it, or it is minimised or closed, a screenshot is **not saved** (you get a warning), and a recording pauses ("application hidden") and leaves that time out.
   - Untick an evidence item to leave it out of the upload.
   - Your results are saved on this computer as you work. If the bridge closes (or crashes) before you publish, it offers to restore them at the next start, or when you open that test again.
4. When a step fails, click **🐞 Report bug for this step**. See [Reporting bugs](#reporting-bugs).
5. Check the **Result** panel. The outcome is worked out from the steps: any failed step makes it Failed, otherwise any blocked step makes it Blocked, and all passed makes it Passed. You can override it with Blocked or N/A. Then click **Publish** (Ctrl+Enter). Bugs you raised are linked to the result. If some steps are not marked, the bridge says how many ("Only 5 of 21 steps are marked") before publishing. To run the same test again, click **↻ New run** or click the test again in the Test Explorer.

Publishing does the following:

```
POST  _apis/test/runs                                    run for the test point
GET   _apis/test/Runs/{run}/results                      result id
POST  _apis/test/Runs/{run}/Results/{id}/attachments     evidence (?iterationId&actionPath for step screenshots)
PATCH _apis/test/Runs/{run}/results                      outcome + iterationDetails.actionResults (per-step)
PATCH _apis/test/runs/{run}                              Completed
PATCH _apis/test/Runs/{run}/results                      associatedBugs (bugs raised during the test)
```

If a step fails before the run is completed, the run is set to **Aborted**, so no runs are left "In progress".

## Evidence and steps

- **Screenshots** are linked to the step you take them on (📷 on the step card, or F7 for the current step).
- **Recordings** are linked to the step that is current when you press **Record**. Set `evidence.recording_links_to: "test"` in `config.yaml` to link them to the whole test instead.
- **Change a link:** right-click an item in the Evidence list → **Link to** → a step or *Whole test*.
- **Publishing** stores the step results first and then uploads each file to its step. The panel lists where each file went (`→ step 4` / `→ whole test`). If Azure DevOps refuses a step link, the file is attached to the whole result and you are told why. A file that cannot be uploaded at all does not undo the published result, and stays in the list.
- **Add to a run that is already published** (for example a screenshot you took afterwards): link the item to its step, then click **＋ Add to published run…** and paste the run's address from Azure DevOps (it contains `runId=…&resultId=…`) or just the run number. The app shows which test case the run belongs to and what will be added, and skips files already uploaded to that run. Re-linking an item that was already uploaded adds another copy on the new step; the old copy stays where it was, because Azure DevOps cannot move an attachment.
- Step links use the Test Results service (`vstmr.dev.azure.com`) with `iterationId` and `actionPath`; on Azure DevOps Server they use the normal server address.

## Reporting bugs

In Azure DevOps a bug is a **work item** of type *Bug*. It is not part of the test case. It is **linked** to it:

```
Test Plan ─ Suite ─ Test point ─(run)─ Test result ──associated──┐
                        │                                        │
                    Test case ◄──── "Tested By" link ──────── Bug work item
                                                               (Repro Steps, Severity, Found In,
                                                                Area/Iteration, attachments)
```

MAS-QA-Bridge builds these links the way the ADO web Test Runner does. Open the form with:

- **🐞 Report bug for this step** on a failed step (pre-filled from that step),
- **🐞 Report bug…** in the Result panel, or **Ctrl+B**,
- **🐞 Report bug** in the header. With no test selected this creates an *exploratory* bug that is not linked to a test case.

Publishing a Failed result with no bug raised asks whether to report one first.

![Bug form](docs/bug_form.png)

The form is pre-filled. You review it and add context:

| Section | Filled from | Why developers need it |
|---|---|---|
| Title | test case + the "actual result" of the failing step | Found in searches and on boards: *Screen – symptom* |
| Severity / Priority / Reproducibility | defaults in `config.yaml` | Triage order; "Intermittent" changes how devs investigate |
| Found in build | the .exe's version resource (`bug.app_version` overrides it) | So they debug the right build |
| Area / Iteration / Assigned to / Tags | ADO lists (area and iteration paths loaded from your project) | Routes the bug to the right team |
| Summary, Preconditions | generated summary; preconditions typed by you | Context and the starting state |
| Steps to reproduce | the test case steps up to the failing one, which is highlighted | Exact reproduction |
| Expected vs Actual | the step's expected result vs your comment | The actual defect |
| Environment | OS build, display resolution and DPI, configuration, locale, tester, time | Rules out environment-specific causes |
| Evidence | this test's screenshots and recordings (the failing step's first) | Screenshots appear inline, videos are attached |

The **Preview** tab shows exactly what the developer will see:

![Bug preview](docs/bug_preview.png)

When you submit, the app:

1. uploads each piece of evidence (`POST _apis/wit/attachments`),
2. creates the bug (`POST _apis/wit/workitems/$Bug`) with Repro Steps, System Info, Severity, Priority, Found In, Area and Iteration, Tags and Assigned To,
3. adds relations: **Tested By** to the test case, a **Hyperlink** to the test run, and **AttachedFile** for each piece of evidence,
4. associates the bug with the test result, now if the result is already published or at publish time otherwise.

It only sends fields that exist in your project's process (Agile, Scrum and CMMI differ), and tells you which ones it skipped. Fields that **your project requires** beyond the standard ones (for example *Detected in Phase* or *Requirement Add On*) are read from Azure DevOps when the app starts and shown in the form under **Required by your project**, as dropdowns where Azure DevOps defines the allowed values. A value you always use can be pre-filled in `bug.extra_fields` in `config.yaml` using the field's reference name (for example `{"Custom.DetectedInPhase": "System Test"}`). For projects on the **Basic** process, set `bug.work_item_type: Issue`. If your process has custom required fields, supply them in `bug.extra_fields`.

**If submission fails** (a rule error, an expired PAT, a network error), the form stays open with the reason and the report is saved to `temp_evidence/bug_drafts/` as JSON and an HTML preview. Nothing is lost, and you can use **Load draft…** to retry.

## First run against a real Azure DevOps project

1. Try `python main_window.py --demo` first. In demo mode, a bug whose title contains `[simulate error]` shows the failure path.
2. Use a **sandbox project or test plan** for the first bugs, or tag them `[TEST]`.
3. Create a PAT with **Test Management: Read & write** and **Work Items: Read & write**, then set `ADO_PAT`.
4. Fill in the `ado:` and `bug:` sections of `config.yaml`.
5. Click **Check ADO**. It runs read-only checks: PAT, test plans, the Bug type and its required fields, and area/iteration paths. All rows should be ✅ before you file anything.
6. File one exploratory bug with the header button, then open it in ADO and check the fields, inline images and attachments.
7. Then run a real test case: fail a step, report the bug, and publish.

## Troubleshooting Azure DevOps sign-in

| Message | Cause and fix |
|---|---|
| "config.yaml still has the example value(s)" | Set `ado.organization` (the name in `https://dev.azure.com/<organization>`) and `ado.project`. |
| "TF401320: Rule Error for field <name>" when submitting a bug | Your project requires that field. The form adds it (highlighted, with the allowed values) so you can fill it in and submit again, and your report is kept as a draft. The form also asks for every required field up front. **Check ADO** lists them with their reference names, so a value you always use can go in `bug.extra_fields`. |
| "Not found: check ado.organization, ado.project and ado.base_url" | The **project** is the name right after the organization in your address (`https://dev.azure.com/<organization>/<PROJECT>` or `https://<organization>.visualstudio.com/<PROJECT>`). A test plan or team name is not a project. **Check ADO** lists the projects your token can see when it can. |
| "Azure DevOps rejected the sign-in" | The message lists the organization, project and where the token was read from (with its length, never the token). Check these in order: right organization and project, token not expired and created for that organization, scopes *Test Management* and *Work Items* (Read & write). |
| The token length shown is not about 52 | `ADO_PAT` holds something else. Set it again with `setx ADO_PAT "<token>"`. |
| Changed `ADO_PAT` but nothing changes | Programs started by **double-clicking** use Explorer's environment, which `setx` does not update. Sign out and in again (or restart Windows Explorer). A program started from a **new** Command Prompt window sees it immediately. |

## Files

| File | Role |
|---|---|
| `app.py` | Entry point of the packaged .exe: writes any startup failure to `mas_qa_bridge_crash.log`. |
| `main_window.py` | Entry point. Builds the window and connects all the pieces. Slow work runs on background threads. |
| `widgets.py` | UI parts: Test Explorer, Step Runner (step cards), Evidence panel, Result panel, host frame. |
| `theme.py` | Dark theme stylesheet and colours for each outcome. |
| `window_manager.py` | Launches the app, finds its window (`EnumWindows` + `psutil` process tree) and places it with **align** (default), **reparent** (`SetParent`) or **dock** mode. |
| `evidence_capture.py` | `mss` capture of the host area: PNG screenshots, GIF (`imageio`) or MP4 (`cv2`). |
| `ado_test_api.py` | Azure DevOps REST client (7.1): browsing test plans, step parsing, runs/results/attachments, bugs. |
| `autosave.py` | Saves unpublished results as you work and restores them after the bridge was closed. |
| `single_instance.py` | One bridge per Windows user: a second start brings the open copy to the front. |
| `qa_session.py` | Data model of one test execution: steps, their outcomes, evidence, timing and bugs raised. |
| `bug_report.py` | Structure of a bug report, its validation, the Repro Steps HTML, and local drafts. |
| `bug_dialog.py` | The "Report a bug" form: pre-filled, validated, with a live preview. |
| `run_as.py` | Launching as administrator (UAC) or as another user; elevation checks; Credential Manager. |
| `self_test.py` | `--self-test`: checks an installed build without opening a window. |
| `packaging/`, `.github/workflows/` | PyInstaller spec and the Windows build, smoke test and packaging pipeline. |
| `system_info.py` | Environment details: the .exe version, OS build, display/DPI, locale, tester. |
| `demo_data.py` | `--demo`: sample ADO data plus the sample app. |
| `tests/` | `pytest` tests that run offline against the demo data. |

## Run as: me / administrator / different user

A program started normally runs as the **same Windows account, with the same elevation**, as the program that started it. So if you start MAS-QA-Bridge as administrator, or with *Run as different user*, then **"Run as: me"** launches the application under test as that same account.

To launch it differently from how MAS-QA-Bridge is running, use the header selector:

| Choice | How | Notes |
|---|---|---|
| **Run as: me** | normal launch | same account and elevation as MAS-QA-Bridge |
| **Run as: administrator** | UAC prompt (`runas`) | On a standard account, UAC asks for an admin's credentials, and the app runs as that admin. |
| **Run as: different user…** | `CreateProcessWithLogonW` (same as Explorer's *Run as different user*) | Asks for an account and password. The password can be remembered in **Windows Credential Manager**, and is never written to config. The app runs with that user's profile, not elevated. |

**Embedding elevated apps:** Windows (UIPI) does not let a non-elevated program take over an elevated window. If you choose *administrator* while MAS-QA-Bridge is not elevated, the app offers to **restart MAS-QA-Bridge as administrator** (recommended; the app is then embedded as usual), or to run the app in a **separate window** (evidence recording still captures the area). Apps started as a *different user* (not elevated) can be embedded normally.

The account the app ran as is added to every bug's **Environment** section ("Application ran as").

## What the application inherits from the dashboard

A program started by the dashboard inherits its account, elevation and **environment variables**. The dashboard's own runtime adds some variables for itself (`QT_PLUGIN_PATH`, `QML2_IMPORT_PATH`, `_PYI_*`, `DLIB_*`). An application that uses a different version of Qt, or reads such variables, can misbehave when it inherits them: in one real case a page of the application stayed empty only when it was started from here, and those variables were the only difference from a copy started from Explorer. The dashboard therefore removes them (and `ADO_PAT`, plus anything pointing into the dashboard's own folder) before starting the application. Adjust this under `app.environment` in `config.yaml`: `clean: false` passes everything else through unchanged (`ADO_PAT` is still removed), `remove` drops more names, `set` adds variables. The `Log → Compare how the application was started` report lists the variable *names* of every copy, so you can check what was passed.

## Embedding modes (header drop-down)

| Mode | How | Best for |
|---|---|---|
| **Align (keeps its own frame)** — default | Nothing about the window is changed: it keeps its frame, styles, owner and parent. It is only moved and sized over the centre panel, follows the dashboard when it moves or resizes, is minimised and restored with it (its own dialogs too), and is brought back on top when the dashboard is activated. | **MAS**, and any app whose pages are built lazily (Options pages drew empty in the other modes). |
| **Embed (SetParent)** | The window becomes a real child of the dashboard. | Classic Win32, WinForms, Delphi and VB6 apps. |
| **Dock (overlay)** | A borderless window, *owned* by the dashboard, positioned exactly over the centre panel. | Apps that misbehave when re-parented: Chromium/Electron, some WPF, apps that lose their menu bar. |

Troubleshooting modes, for finding out which step breaks an application:

| Mode | What it does |
|---|---|
| **Find window only** | Finds the window and leaves it exactly as it is. |
| **Test A: resize only** | Moves/sizes the window over the panel (no style change). |
| **Test B: frame only** | Removes the caption and borders, keeps the position. |
| **Test C: child only** | Makes it a child of the panel, keeps its own size. |
| **Launch only** | Starts the application and does nothing else (no window search). |

Switching to a troubleshooting mode while a window is placed releases it first.

Microsoft doesn't recommend cross-process `SetParent`: the two apps' input queues get linked, so if one freezes the other can too. Align and Dock avoid this, so try them if an app behaves oddly when embedded.

### Start-up settings (`app:` in `config.yaml`)

| Setting | Default | Meaning |
|---|---|---|
| `embed_mode` | `align` | Mode selected at start (`align`, `reparent`, `dock`, `find`, `exp_resize`, `exp_frame`, `exp_child`, `none`). |
| `window_find_timeout_seconds` | `60` | How long to wait for the application's window. Raise it for a slow-starting application. An older `config.yaml` may still say `20`. |
| `settle_seconds` | `6` | After the window appears: wait until the application is idle, then this many seconds, before touching the window. Changing a window while the application is still building its forms can leave pages empty. |
| `launch_method` | `direct` | `direct`: the dashboard starts the application. `detached`: started through `cmd /c start`, like a shortcut, so the dashboard is not its parent. `detached` refuses paths or arguments containing `& \| < > ^ % ! "`, which cmd.exe would interpret. |
| `on_exit` | `release` | When the dashboard closes: `release` leaves the application running on the desktop, `terminate` closes it. |

## When a page of the application draws incorrectly in the dashboard

Some applications draw part of a page with separate child windows (older Windows controls such as classic text boxes and drop-downs). Embedding can confuse them, or a different DPI scaling between the dashboard and the application can displace them. Quick checks:

1. Switch the header to **Align** (the default). The application then keeps its own, unchanged window placed over the panel, so this class of problem disappears. This fixed the empty *General* and *Build Label Setup* Options pages in MAS.
2. Click **Pop out**: if the page is fine on the desktop, the problem is specific to embedding.
3. Hide the Test Explorer (**Ctrl+E**) or enlarge the dashboard: if the page then draws, the application needs more room than the panel gave it.
4. If the application behaves differently when started from the dashboard than when you start it yourself, a program started by the dashboard inherits the dashboard's account and elevation, so **start the dashboard the same way you start the application** (same account, same "Run as administrator" choice) and keep **Run as: me**. To compare how the two were started, open **Log → Compare how the application was started** (Ctrl+Shift+P) once with the application started from the dashboard and once with a copy you started yourself. It lists account, folder, session, elevation and the *names* of the environment variables (never their values). Start the dashboard as administrator so it can read other accounts' processes.
5. With the broken page on screen, open **Log → Diagnose application window** (Ctrl+Shift+D). It saves a report of the application's windows (sizes, DPI awareness, every child window) in the evidence folder and copies it to the clipboard - send that file along with a screenshot.

## Known limitations

- A dashboard that isn't running as administrator cannot embed an elevated app (UIPI). Use *Restart as administrator*.
- UWP/Store apps (for example the Windows 11 Calculator) cannot be embedded.
- Evidence is checked for windows covering the application, but not for things drawn *inside* it (a tooltip of another program, for example).
- Only one copy of the bridge runs per Windows user: starting it again brings the open copy to the front. A copy running as administrator cannot be brought forward from a normal one; you are asked instead.
- Step-level attachments use the `iterationId`/`actionPath` query parameters. If a server rejects them, the file is attached to the result instead and a warning is logged.
