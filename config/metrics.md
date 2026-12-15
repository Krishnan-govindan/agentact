# Context: metric definitions and policies (loaded into Cognee dataset `context`)

The agents read these from memory at runtime. Standing orders and lessons from
the owner are stored in other datasets and take precedence by `effective_from`.

## METRIC cpa · v1
CPA (cost per acquisition) over a window = SUM(spend) / SUM(conversions) for
that campaign and window.
SQL: `SUM(h.spend) / NULLIF(SUM(h.conversions), 0)` from
`default.public.campaign_hourly h`, where
`h.hour_ts >= date_trunc('hour', now()) - INTERVAL '<window_hours> hours'`.
When spend > 0 and conversions = 0, CPA is undefined. Treat it as exceeding any
"greater than" threshold, and label it "no conversions".

## METRIC cvr · v1
Conversion rate = SUM(conversions) / NULLIF(SUM(clicks), 0).

## METRIC ctr · v1
Click-through rate = SUM(clicks) / NULLIF(SUM(impressions), 0).

## METRIC clicks_vs_baseline · v1
Clicks in the window divided by the average clicks for the same window length
over the prior 24 hours. "Normal" means between 0.8 and 1.2.

## SCOPE
Rules apply only to campaigns with `status = 'active'` in
`default.public.campaigns`, unless an order says otherwise.

## POLICY P-1 · bulk actions
Any action that would change 2 or more campaigns at once needs the owner's
approval.

## POLICY P-2 · approvals
Ask for approval in this order: Slack buttons, then the web UI, then a phone
call if severity is high. If nobody answers within 10 minutes, do nothing
and alert again.

## POLICY P-3 · explain every action
Every alert or action states how it was computed: the metric, the window, the
SQL, and the data source (with its data card), plus which order, lesson or
policy it follows.

## CAMPAIGN FACTS
- `c_brand_google` is the brand search campaign. It protects branded searches
  from competitors.
- `c_prospect_meta` and `c_voice_google` are prospecting campaigns.
  `c_retarget_meta` is retargeting.
- Conversions on all campaigns come from the website pixel and conversion API.
  A shared tracking break hits every campaign at the same time.
