# Console screenshots

The captures were taken on 2026-12-01 (the start screen on 2026-12-02), before
the final tab-label pass of the console redesign: on the images the strip reads
`Trees` / `Plans` — the current labels are **Attack Trees** / **Plan** — and the
Findings panel is still titled "Findings & Endpoints" (now "Findings", with
Endpoints a tab of its own). The layout regimes, the chat column beside the
tabbed block and the panel contents are those of the current console; the
section names below follow the current tab names.

## Layout regimes

The console has two layout regimes
([architecture §10.1](../development/architecture.md)), switched by a CSS
relayout of the terminal size:

| Regime             | Terminal size                             | Layout                                                                                                |
| ------------------ | ----------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `wide`             | ≥ 100 × 24                                | The chat column (1fr) beside the tabbed block (2fr); the strip carries the seven right-hand tabs.     |
| `narrow` (stacked) | fewer than 100 columns                    | Everything under a single tab strip that gains a leading **Chat** tab; the active tab fills the body. |
| `short` (stacked)  | fewer than 24 rows, wide enough otherwise | The same stacked layout as `narrow`.                                                                  |

The file names encode the capture: `<regime>-<width>x<height>-<tab>.svg`, where
`<tab>` is the active right-hand tab — `activity`, `findings`, `endpoints`,
`trees`, `plan`, `approvals`, `session`; `chat-activity` is the default view
(chat column beside the Activity tab), `help` the `f1` key reference opened
over the Session tab, `start` the start screen. In the stacked regimes the
strip leads with the **Chat** tab (the chat column itself); a right-hand tab
active, the chat column hides and that tab's panel fills the single body cell.

## Start screen

`swarmy` started without a config opens the start screen (the config picker):
`↑`/`↓` select, `enter` open — `1` New scan, `2` Help, `3` Exit.

[![The start screen: the swarmy logo above the New scan / Help / Exit menu](wide-140x40-start.svg)](wide-140x40-start.svg)

## Wide layout — 140 × 40

### Chat + Activity — the default view

[![The wide console: the chat column beside the Swarm Activity panel](wide-140x40-chat-activity.svg)](wide-140x40-chat-activity.svg)

### Findings

[![The Findings tab](wide-140x40-findings.svg)](wide-140x40-findings.svg)

### Endpoints

[![The Endpoints tab](wide-140x40-endpoints.svg)](wide-140x40-endpoints.svg)

### Attack Trees

[![The Attack Trees tab](wide-140x40-trees.svg)](wide-140x40-trees.svg)

### Plan (panel "Progress & Plans")

[![The Plan tab: the Progress & Plans panel](wide-140x40-plan.svg)](wide-140x40-plan.svg)

### Approvals (panel "HITL Approvals")

[![The Approvals tab: the HITL Approvals panel](wide-140x40-approvals.svg)](wide-140x40-approvals.svg)

### Session

[![The Session tab](wide-140x40-session.svg)](wide-140x40-session.svg)

### Key reference (`f1`)

[![The f1 key reference over the Session tab](wide-140x40-help.svg)](wide-140x40-help.svg)

## Stacked layout — 99 × 40 (`narrow`)

### Activity

[![The stacked console at 99 × 40: the Swarm Activity panel](stacked-99x40-activity.svg)](stacked-99x40-activity.svg)

### Session

[![The stacked console at 99 × 40: the Session panel](stacked-99x40-session.svg)](stacked-99x40-session.svg)

## Stacked layout — 140 × 23 (`short`)

### Activity

[![The stacked console at 140 × 23: the Swarm Activity panel](short-140x23-activity.svg)](short-140x23-activity.svg)
