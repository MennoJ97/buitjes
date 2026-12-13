# Buitjes

Self-hosted precipitation radar and short-range nowcast for the Netherlands,
built on KNMI's seamless ensemble. *Buitje* is Dutch for a passing shower.

*Mostly written by an AI coding assistant — see [Built with AI assistance](#built-with-ai-assistance).*

![The radar map, showing a rain band over the North Sea, halfway to the Dutch coast](docs/images/map.png)

It answers one question well — **is it going to rain on me, and when** — and
answers it with the uncertainty intact, because a single number for something
as twitchy as convective rain is a number that will be wrong.

## What it does

- **A radar map** covering the last hour of observations and the next six hours,
  scrubbable on a timeline that marks which part is measured (`observed`), which
  is extrapolated (`nowcast`), and which is model (`forecast`). The distinction
  matters more than the pixels do. Where no radar can see, the readout says so
  rather than saying "dry".

- **Twenty members shown as one field, without flattening them.** The map draws
  the *probability-matched mean*: the ensemble mean decides where the rain is,
  and the members' own distribution decides how hard it falls. Averaging alone
  smears one shower across twenty guesses at its position; a median erases it
  entirely unless half the members hit the same square kilometre.
- **The whole map redrawn as either end of the ensemble.** *Expected* is that
  field; *Low* and *High* swap it for the tenth and ninetieth percentile of what
  the members put near each pixel, so the gap between them is the argument the
  ensemble is having, everywhere at once rather than only where you sampled it.
- **Hover anywhere** for the rain rate under the cursor and the band around it;
  click for a full forecast at that exact coordinate rather than snapping to a
  preset location.
- **A looping radar on the detail page**, centred on the location: the last
  hour measured and the next two extrapolated. The charts say how much and
  when; only a picture says which way it is coming from, and whether a shower
  will hit you or pass five kilometres north.
- **Point forecasts with real ensemble spread** for locations you configure —
  p10/p25/median/p75/p90 and a probability of rain per five-minute step, taken
  by sampling all 20 KNMI members while the timestep is in memory. Probability
  comes in two flavours: on your square kilometre, and within ten of them. The
  second is usually what you meant, because members disagree about where a
  shower will land long before they disagree that one is coming. Each document
  opens with the hour of radar *behind* it — the same frames the map loops over,
  one number per step and no band, because a measurement has none — so the chart
  answers "is it raining now" as well as "will it", and it is refreshed as each
  new radar frame lands rather than only when a forecast cycle does.
- **A chart whose line and band are the same kind of number.** The obvious
  candidates for the line are both unreadable at one point through time: the
  members' median is dry unless half of them rain on that exact square
  kilometre, and the drawn field is dealt by rank across the domain, so it sits
  at zero until the cell climbs into the wettest few percent and then jumps —
  which had a line peaking half an hour after the band around it. What is drawn
  is the neighbourhood median with its own p10–p90, the same statistic the map's
  *Low* and *High* carry, read at that location. The field and the per-cell
  percentiles stay published beside it; they are honest numbers, just not ones
  to draw as a line.
- **Alerts.** "Tell me when it is about to rain at home", delivered to any
  webhook — ntfy, Gotify, Home Assistant, a two-line script. Fires on the edge
  and then stays quiet, because an alerting system's real failure mode is
  crying wolf twelve times for one shower. A rule can watch the median, a
  percentile, the drawn field, or the probability itself — the median never
  crosses for a shower only a third of the ensemble puts on your street, so for
  those it is the wrong question rather than a stricter one. `field` is usually
  the plainest: it fires when the map would paint rain on your location, which
  is both what most people mean and what they will see on the page the alert
  points at.
- **A JSON API** shaped for a homepage dashboard widget — and, for a client
  that cannot be a configured location, the same document for any coordinate:
  `/api/point?lat=52.37&lon=4.90` samples the published frames on demand, band
  and all. It says `out_of_coverage` rather than a confident line of zeros once
  you leave the radar's domain.
- **Five basemaps**, dark through high-contrast, none needing an API key.
- **A record of how good it was** (opt-in, `VERIFY_DIR`). Every forecast is
  scored against the radar that later measured the same moment, so over time
  you can see how far ahead it can be trusted: hit rates and a fractions skill
  score per lead time, whether the band's p10 and p90 are breached as often as
  they should be, and the same for the probabilities at your own locations.
  Each score sits beside persistence, so months can be compared on how much
  the forecast added rather than on how hard their weather was. The whole-map
  scores are on a page of their own, `accuracy.html`, with charts by lead time
  and day and what each term means; it is linked from the map's About dialog
  and rebuilt from the record every hour. The locations' scores stay off it.

![The forecast detail page: the looping radar, and ensemble spread on every series](docs/images/forecast.png)

## How it works

```
┌──────────────────────── docker compose ────────────────────────┐
│                                                                │
│  ingestor (Python)                weather-app (Rust / axum)    │
│  ─ subscribes to KNMI's MQTT      ─ serves the frontend        │
│    notification service           ─ /api/config   the manifest │
│  ─ decodes NetCDF4 (h5py)         ─ /api/frames/<file>.webp    │
│  ─ 20 members → one field (pmm)   ─ /api/point/<name>          │
│  ─ resamples rows to Mercator     ─ /api/point?lat=&lon=       │
│  ─ + a p10/p50/p90 spread frame   ─ /api/current/<name>        │
│  ─ encodes 16-bit WebP frames     ─ /api/conditions            │
│  ─ scores forecasts (opt-in)      ─ /api/accuracy  the scores  │
│                                   ─ /healthz  data freshness   │
│                                   ─ /livez    is it serving?   │
│           │                                ▲                   │
│           ▼                                │                   │
│   docker volume "frames": *.webp + manifest.json + the point   │
│   documents (ro for the server, which never writes)            │
└────────────────────────────────────────────────────────────────┘
```

**Why two languages.** The scientific formats have mature Python tooling (h5py,
pyproj) and nothing worth using in Rust. So Python does the science once per
cycle and the Rust server stays a dumb, fast file server of pre-baked frames.
The halves share nothing but a volume, and **the manifest is the contract** —
written last and atomically, so a reader gets either the whole old cycle or the
whole new one, never a mixture.

**The frame format.** Lossless WebP, with rain rate as a 16-bit fraction of
full scale split across R (high byte) and G (low byte), and blue flagging the
pixels no radar measured — about a quarter of an observed frame, which used to
be published as though it were dry. Frames are opaque, and dry is a rate of
zero rather than an alpha of zero: a browser reads a pixel back through a 2D
canvas, which premultiplies, so anything stored under alpha zero comes back as
zeros — which had been quietly swallowing the blue flag ever since it was added.
Opaque frames also came out 5% smaller.
The frontend recombines the bytes in a WebGL shader and applies the colour ramp
on the GPU, so changing the palette costs no refetching. Dry pixels are fully
zeroed rather than merely transparent — the long uniform runs are what keep a
780×780 frame around 30 KB.

**A band for every pixel, not just the configured points.** Alongside each rain
frame is a second one carrying p10, p50 and p90 of the ensemble — three rates,
one byte each. A byte is enough because the scale is logarithmic: over the
ramp's own range a step is 2.8% *of the rate*, finer than KNMI's 0.01 mm/h
quantisation at the bottom and far finer than a colour ramp can show, where the
16-bit linear encoding the rain frames use spends its precision at 90 mm/h
where nobody can read it.

The percentiles are taken after each member's maximum over a small
neighbourhood, and that is the part that matters. Percentiles of one square
kilometre are dominated by the members disagreeing about *where* a shower lands
rather than whether one is coming, so on 60% of the pixels the map paints rain
such a band has its lower edge pinned to zero — it can say "up to" and never "at
least". A radius turns that position disagreement into a spatial tolerance. It
also lifts the whole band, so too wide and it climbs off the field it describes:
at 3 km the drawn value still falls inside the band 91% of the time, at 20 km
only 66%. `SPREAD_RADIUS_KM` documents the trade and blank switches the layer
off; it is a separate file so a reader who never opens it never downloads it.

The same three numbers are sampled into each configured location's document
while the members are in memory, which is what the detail chart draws. The
measured hour has none of this and never will — radar is one number, not twenty,
and a measurement has no percentiles to take — so the observed frames carry no
companion, the map shows the measurement itself whichever end is selected, and
the readout says `measured` rather than naming a band it does not have.

**The timestep that isn't there.** Roughly once a cycle, somewhere around the
three-hour lead, KNMI's blend publishes a dead step: all twenty members
byte-identical, the field empty but for a stripe of exactly 1.00 mm/h along the
southern edge of the domain. Read literally it is five minutes of nationwide dry
in the middle of a rain band — a hole in the chart, a blank frame in the loop,
and a shower the summary line calls over an hour early. An ensemble whose
members agree to the bit is the one thing a real ensemble cannot be, so the
ingestor catches it on that, stands in for it with the member-wise average of
the steps five minutes either side, and publishes the result marked
`estimated` — a badge on the map, a hairline on the chart. Where there is
nothing either side to stand in for it, the step is dropped instead: a gap in
the timeline is the honest answer, and "we don't know" beats "it's dry"
everywhere else in this app too.

**Why rows get resampled.** MapLibre stretches an image across four corners
linearly *in Web Mercator space*. KNMI's grid is regular in latitude, and
latitude is not linear in Mercator, so handing the grid over unchanged would
misplace rain by kilometres away from the middle of the domain.

**Keeping score.** Each radar frame that lands is compared with every forecast
frame still on disk that predicted that moment. That is one per cycle from the
last six hours, so one observation scores every lead time at once. Only the
scores are kept, in a SQLite file outside the frames volume, and every column
is a sum rather than a ratio, so a month of rows adds up into one honest
number instead of an average of averages. The band is checked by putting the
radar through the same neighbourhood maximum the band was built over, and
comparing in the band's own byte encoding. Without that, a calibrated band
would read as too narrow. Every row also scores persistence, the radar at the
moment the forecast was made held still, over the same pixels. A July of
showers will always score below a January of rain bands, and only the gap over
persistence says whether the forecast itself did worse. A forecast frame is
kept on disk until it has been scored, and a radar frame for six hours, so the
extra disk this costs stays at about 100 MB. `python -m ingestor.verify`
prints skill by lead time; `--by month` puts the months side by side.

**Checking the radar too.** All of that trusts the radar, and in shallow winter
showers the real-time radar can read a fraction of what falls. So the
automatic weather stations' rain gauges (KNMI's 10-minute station data, about
30 inside the map) are a second reference: every 10 minutes the radar, the
published map to +2 hours, and KNMI's raw ensemble to +1 hour are compared with
them. KNMI's file is recorded when the radar check looks at it, so a cycle the
check *refused* is scored as well, which is how you find out whether a refusal
was the radar's fault. The accuracy page shows the radar's own score and the map's by lead time against the gauges; `python -m ingestor.verify --gauges` prints all of it, refusals included. Thirty
points are a thin sample; read it over days, not cycles. `GAUGES=0` turns it
off.

## Running it

Needs Docker and a free [KNMI Open Data](https://dataplatform.knmi.nl/) API key.

```bash
git clone https://github.com/MennoJ97/buitjes.git && cd buitjes
cp .env.example .env      # then put your KNMI key in it
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Open <http://localhost:3000>. The first cycle takes a minute or two to arrive;
the page says so rather than showing an empty map.

Everything is configured through `.env`, which documents each option and why it
has the default it does — including which locations get point forecasts, the
alert rules, and what CORS, API keys and rate limiting each actually protect
you from.

For a real deployment, put it behind a reverse proxy rather than publishing
port 3000: `docker-compose.yml` carries Traefik labels and a rate limiter, and
`BUITJES_HOST` and `BUITJES_MIDDLEWARES` in `.env` set the hostname and the
middleware chain. If this ends up on a subdomain of a site you already run,
`SITE_HOME_URL` links the header back to it; unset, as it ships, there is no
such link. Set `PUBLIC_URL` to the address people reach this at: the server
writes it into the pages' canonical link and link-preview tags, which are left
out until it is set (so is the optional Umami tag, `UMAMI_WEBSITE_ID`). Two
things worth knowing before you do:

- Put an auth middleware in front and you can leave both `API_KEYS` and
  `CORS_ALLOWED_ORIGINS` empty. The key was only ever an identifier — a string
  shipped inside a web page is readable by anyone who opens devtools — and a
  dashboard widget that renders **server-side** never makes a browser request
  at all, so it consults neither.
- `/healthz` reports on the *data*, not on whether the process can serve: it
  returns 503 once the newest forecast passes `MAX_MANIFEST_AGE_SECONDS`. Don't
  wire it into a load balancer health check, or an upstream outage will take the
  whole site down instead of showing the stale-data banner it was built for.
  `/livez` is the one to probe: it answers 200 whenever the process is serving,
  whatever the data looks like. The container healthcheck uses it, and Traefik
  drops an unhealthy container from its routing table — so that endpoint decides
  whether the site exists.
- Losing the healthcheck as a stall signal is what `STALL_ALERT_SECONDS` covers:
  the ingestor sends one alert when the forecast stops advancing, and one when
  it resumes. It needs only `ALERT_WEBHOOK_URL`, not `ALERT_RULES`.

## Data

| | |
|---|---|
| Forecast | KNMI `seamless_precipitation_ensemble_forecast_members` 1.0 — a pySTEPS/NWP blend, 20 members, 5-minute steps to +6 h, reduced to one field by probability matching (Ebert 2001) |
| Observed | KNMI `nl_rdr_data_rtcor_5m` real-time corrected radar composite |
| Conditions | [Open-Meteo](https://open-meteo.com/) ensemble, for temperature, wind, solar and the beyond-6-hour rain outlook |
| Basemaps | [OpenFreeMap](https://openfreemap.org/) vector styles, and [OpenStreetMap](https://www.openstreetmap.org/)'s own raster tiles — both keyless, both OSM data |

KNMI open data is CC BY 4.0. This is a hobby project and not an official KNMI
product — for warnings, go to [KNMI](https://www.knmi.nl/) itself.

Inspired by [Nimbus](https://nimbus.yannick.cloud).

## Built with AI assistance

Most of the code here was written by [Claude Code](https://claude.com/claude-code),
working from my direction and against my review. `git log` is the precise record:
every non-merge commit but the first carries a `Co-Authored-By` trailer naming the
model, and the messages set out the reasoning and the measurements behind each
change.

Saying so because you should know what you are reading, not as an apology for it.
Read it the way you would read any code whose author you have not met.

## License

[MIT](LICENSE). KNMI's data has its own terms — CC BY 4.0 — which this licence
does not cover or override.
