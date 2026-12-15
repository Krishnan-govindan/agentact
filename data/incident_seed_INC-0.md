INCIDENT INC-0 · 2026-11-28 (Black Friday) · SYNTHETIC demo history

What happened: an automated rule paused the brand search campaign
(c_brand_google) during a CPC spike. For about 3 hours, people searching for
our brand name saw a competitor's ad first.

Root cause: the rule treated the brand campaign like prospecting. A higher CPA
on brand terms is usually worth paying, because those searchers are already
looking for us.

Owner's lesson from that incident: never pause the brand campaign without
asking first. Alert and ask instead.

Applies to: c_brand_google, and any campaign with objective = brand.
