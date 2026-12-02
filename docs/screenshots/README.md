# Console screenshots

## Layout regimes

The console has two layout regimes
([architecture §10.1](../development/architecture.md)), switched by a CSS
relayout of the terminal size:

| Regime             | Terminal size                             | Layout                                                                                                |
| ------------------ | ----------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `wide`             | ≥ 100 × 24                                | The chat column (1fr) beside the tabbed block (2fr); the strip carries the seven right-hand tabs.     |
| `narrow` (stacked) | fewer than 100 columns                    | Everything under a single tab strip that gains a leading **Chat** tab; the active tab fills the body. |
| `short` (stacked)  | fewer than 24 rows, wide enough otherwise | The same stacked layout as `narrow`.                                                                  |

The file names encode the capture: `<regime>-<width>x<height>-<tab>.svg`.

## Start screen

`swarmy` started without a config opens the start screen (the config picker):
`↑`/`↓` select, `enter` open — `1` New scan, `2` Help, `3` Exit.

[![The start screen: the swarmy logo above the New scan / Help / Exit menu](wide-140x40-start.svg)](wide-140x40-start.svg)

## Wide layout — 140 × 40

### Chat + Swarm Activity — the default view

[![The wide console: the chat column beside the Swarm Activity tab](wide-140x40-chat-activity.svg)](wide-140x40-chat-activity.svg)

### Findings & Endpoints

[![The Findings & Endpoints tab](wide-140x40-findings.svg)](wide-140x40-findings.svg)

### Endpoints

[![The Endpoints tab](wide-140x40-endpoints.svg)](wide-140x40-endpoints.svg)

### Attack Trees

[![The Attack Trees tab](wide-140x40-trees.svg)](wide-140x40-trees.svg)

### Progress & Plans

[![The Progress & Plans tab](wide-140x40-plan.svg)](wide-140x40-plan.svg)

### HITL Approvals

[![The HITL Approvals tab](wide-140x40-approvals.svg)](wide-140x40-approvals.svg)

### Session

[![The Session tab](wide-140x40-session.svg)](wide-140x40-session.svg)

### Key reference (`f1`)

[![The f1 key reference over the Session tab](wide-140x40-help.svg)](wide-140x40-help.svg)

## Stacked layout — 99 × 40 (`narrow`)

### Swarm Activity

[![The stacked console at 99 × 40: the Swarm Activity panel](stacked-99x40-activity.svg)](stacked-99x40-activity.svg)

### Session

[![The stacked console at 99 × 40: the Session panel](stacked-99x40-chat.svg)](stacked-99x40-chat.svg)

## Stacked layout — 140 × 23 (`short`)

### Swarm Activity

[![The stacked console at 140 × 23: the Swarm Activity panel](short-140x23-chat.svg)](short-140x23-chat.svg)
