"""Tests for alert rules.

Run inside the ingestor image, which has no pytest:

    docker compose run --rm --entrypoint python ingestor -m tests.test_alerts

The behaviour worth testing is not "does it notice rain" — that is one
comparison — but "does it stay quiet", since the failure mode of an alerting
system is firing twelve times for one shower and being switched off.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestor.alerts import (  # noqa: E402
    AlertRunner, AlertState, Rule, describe, evaluate, parse_rules, process,
)

# The environment this file inherits is not empty, and that is not an accident
# of how somebody happened to run it: the header above says to run it through
# `docker compose run`, which hands the container the deployment's own env_file.
# So every check below that turns on a variable being *absent* was really
# asserting that this particular server had not set it. One had. With the
# stack's STALL_WEBHOOK_URL in the environment, "with no STALL_WEBHOOK_URL it
# falls back to the rain one" failed on the server and passed everywhere else —
# the least useful shape a failing test can have, since the thing it reports is
# not the thing that is wrong.
#
# Cleared by prefix rather than by name, so a variable added to either family
# later is covered without anyone having to remember this list exists. Only
# these two: everything else the config reads is either set explicitly by the
# checks that read it, or of no interest to them.
for _inherited in [key for key in os.environ if key.startswith(('ALERT_', 'STALL_'))]:
    del os.environ[_inherited]

NOW = 1_700_000_000
failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        failures.append(name)


def document(*rates, start=None, probability=1.0, location='home', members=None):
    """A point document with one 5-minute step per rate given.

    ``members`` is left out by default, which is what a document written before
    the deterministic stand-in existed looks like — so every check that does not
    pass it is asserting the wording is unchanged for those.
    """
    start = NOW if start is None else start
    precipitation = {
        'series': [
            {'t': start + index * 300, 'median': rate, 'probability': probability}
            for index, rate in enumerate(rates)
        ]
    }
    if members is not None:
        precipitation['members'] = members
    return {'location': {'name': location}, 'precipitation': precipitation}


def fresh_state():
    handle, path = tempfile.mkstemp()
    os.close(handle)
    os.unlink(path)
    return AlertState(path), path


print('parse_rules')
rules = parse_rules('home:0.5:60')
check('one rule', len(rules) == 1)
check('threshold', rules[0].threshold == 0.5)
check('within is seconds', rules[0].within == 3600)
check('defaults applied', rules[0].probability == 0.0 and rules[0].quiet == 3600)

check('bare name works', parse_rules('home')[0].threshold == 0.5)
check('empty fields take defaults', parse_rules('home:::0.4')[0].probability == 0.4)
check('two rules', len(parse_rules('home:1:30; work:0.2:120')) == 2)
check('blank is no rules', parse_rules('') == () and parse_rules('  ;  ') == ())

for bad in ('home:0:60', 'home:-1:60', 'home:0.5:0', 'home:0.5:60:1.5', ':0.5', 'a:b'):
    try:
        parse_rules(bad)
        check(f'rejects {bad!r}', False, '(accepted)')
    except ValueError:
        check(f'rejects {bad!r}', True)

print('evaluate')
rule = parse_rules('home:0.5:60')[0]
check('dry window does not match', not evaluate(document(0.0, 0.1, 0.2), rule, NOW).matched)
check('wet window matches', evaluate(document(0.0, 0.0, 0.9), rule, NOW).matched)
check('onset is the first crossing',
      evaluate(document(0.0, 0.9, 2.0), rule, NOW).onset == NOW + 300)
check('peak is the highest median', evaluate(document(0.0, 0.9, 2.0), rule, NOW).peak == 2.0)

# Rain beyond the lead time is not yet news. The boundary itself counts as
# inside: rain at exactly +60 min is rain in the next 60 minutes.
beyond = document(*([0.0] * 13 + [5.0]))
check('past the lead time is ignored', not evaluate(beyond, rule, NOW).matched)
at_boundary = document(*([0.0] * 12 + [5.0]))
check('the lead time boundary is inside', evaluate(at_boundary, rule, NOW).matched)

# ... and rain in the past is not news at all.
history = document(5.0, 0.0, 0.0, start=NOW - 3600)
check('before now is ignored', not evaluate(history, rule, NOW).matched)

probable = parse_rules('home:0.5:60:0.6')[0]
check('below the probability floor does not match',
      not evaluate(document(0.0, 2.0, probability=0.3), probable, NOW).matched)
check('above the probability floor matches',
      evaluate(document(0.0, 2.0, probability=0.8), probable, NOW).matched)

print('describe')
title, body = describe(evaluate(document(0.0, 0.0, 1.4), rule, NOW), NOW)
check('title names the location and lead time', 'home' in title and 'min' in title, title)
check('body carries the peak', '1.4 mm/h' in body, body)
now_title, now_body = describe(evaluate(document(2.0), rule, NOW), NOW)
check('raining now reads differently', 'Raining now' in now_body, now_body)

# A share of members is only a share because the members disagree. The
# deterministic stand-in publishes one, so every such figure is 0 or 1 and
# "100% of members" is a consensus of nobody. The rules still work on it — "the
# run we have puts rain here" is usable — but the sentence has to say what it
# actually knows, and an alert is read away from any badge that would say which
# product is on air.
det_body = describe(evaluate(document(0.0, 0.0, 1.4, members=1), rule, NOW), NOW)[1]
check('a one-member forecast never claims a share of members',
      '% of members' not in det_body, det_body)
check('and says so, since a notification carries no badge',
      'One run, no ensemble.' in det_body, det_body)
check('a rate rule keeps its peak, which is a real number either way',
      '1.4 mm/h' in det_body, det_body)

# The peak of a probability metric on one member is 0 or 1, so there is nothing
# to quote — the clause goes rather than being reworded.
# Started in the future on purpose: the raining-now branch carries neither a
# lead time nor the floor's parenthetical, so an onset inside the next five
# minutes would assert nothing about either.
prob_rule = parse_rules('home:prob_nearby@0.4:60')[0]
prob_body = describe(evaluate(document(1.0, probability=1.0, members=1,
                                       start=NOW + 600), prob_rule, NOW), NOW)[1]
check('a probability rule on one member drops the peak clause entirely',
      'peaking' not in prob_body and '%' not in prob_body, prob_body)
check('but still says when it starts', 'Starting around' in prob_body, prob_body)

# The floor's parenthetical is the third site and goes the same way.
floor_rule = parse_rules('home:0.5:60:0.6')[0]
floor_body = describe(evaluate(document(0.0, 2.0, probability=1.0, members=1,
                                       start=NOW + 600), floor_rule, NOW), NOW)[1]
check('the probability floor is not quoted as members either',
      'members' not in floor_body, floor_body)

# Twenty members, and a document that says nothing, both read as before.
ens_body = describe(evaluate(document(0.0, 2.0, probability=0.8, members=20,
                                      start=NOW + 600), floor_rule, NOW), NOW)[1]
check('a full ensemble still quotes its share of members',
      '80% of members' in ens_body, ens_body)
check('and a document that does not say keeps the old wording',
      describe(evaluate(document(0.0, 2.0, probability=0.8, start=NOW + 600),
                        floor_rule, NOW), NOW)[1] == ens_body)
check('raining now on one member also carries the note',
      'One run, no ensemble.' in describe(
          evaluate(document(2.0, members=1), rule, NOW), NOW)[1])

# Each cycle republishes a forecast covering *its* next hour, so a document has
# to be built relative to the moment it is evaluated. Reusing one fixed document
# at a later `now` would leave all its rain in the past and match nothing —
# which is a property of the test, not of the rule.
def wet_at(when, rate=1.2):
    return document(0.0, 0.0, rate, start=when)


def dry_at(when, rate=0.0):
    return document(rate, rate, rate, start=when)


print('process: firing once per episode')
state, path = fresh_state()
check('fires on the edge', len(process(wet_at(NOW), rules, state, None, NOW)) == 1)
check('silent while it persists',
      process(wet_at(NOW + 300), rules, state, None, NOW + 300) == [])
check('still silent later',
      process(wet_at(NOW + 1800), rules, state, None, NOW + 1800) == [])

print('process: hysteresis')
# Just under the threshold is not "clearly dry", so the rule stays latched.
check('borderline does not re-arm',
      process(dry_at(NOW + 2100, 0.45), rules, state, None, NOW + 2100) == [])
check('still latched', process(wet_at(NOW + 2400), rules, state, None, NOW + 2400) == [])
# Clearly dry re-arms it.
process(dry_at(NOW + 2700), rules, state, None, NOW + 2700)
check('re-armed by a dry window', not state.entry(rules[0])['active'])

print('process: quiet period')
# Re-armed, but the quiet period has not elapsed since the first alert.
check('quiet period holds', process(wet_at(NOW + 2800), rules, state, None, NOW + 2800) == [])
check('fires again after the quiet period',
      len(process(wet_at(NOW + 3700), rules, state, None, NOW + 3700)) == 1)

print('process: delivery failure does not latch')
state2, _ = fresh_state()


class Refusing:
    def send(self, event, now):
        return False


check('no latch when delivery fails',
      process(wet_at(NOW), rules, state2, Refusing(), NOW) == []
      and not state2.entry(rules[0])['active'])


class Accepting:
    def __init__(self):
        self.sent = []

    def send(self, event, now):
        self.sent.append(event)
        return True


accepting = Accepting()
check('retried on the next cycle',
      len(process(wet_at(NOW + 300), rules, state2, accepting, NOW + 300)) == 1
      and len(accepting.sent) == 1)

print('process: other locations are ignored')
state3, _ = fresh_state()
check('rule only matches its own location',
      process(document(0.0, 5.0, location='work'), rules, state3, None, NOW) == [])

print('state: survives a restart')
state4, path4 = fresh_state()
process(wet_at(NOW), rules, state4, None, NOW)
state4.save()
reloaded = AlertState(path4)
check('latch persisted', reloaded.entry(rules[0])['active'] is True)
check('no repeat after restart',
      process(wet_at(NOW + 300), rules, reloaded, None, NOW + 300) == [])
os.unlink(path4)

print('state: a corrupt file does not stop the loop')
handle, path5 = tempfile.mkstemp()
with os.fdopen(handle, 'w') as stream:
    stream.write('{not json')
check('corrupt state starts fresh', AlertState(path5).rules == {})
os.unlink(path5)

print('state: editing a rule re-arms it')
state6, _ = fresh_state()
process(wet_at(NOW), rules, state6, None, NOW)
edited = parse_rules('home:1.5:60')
check('a changed threshold is a new rule',
      not state6.entry(edited[0])['active'])
state6.prune(edited)
check('the old key is pruned', list(state6.rules) == [edited[0].key])

print('delivery: over a real socket')
# The fakes above prove the latch logic; they prove nothing about whether an
# alert actually leaves the process. This posts to a real server on localhost.
import json as _json  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, HTTPServer  # noqa: E402

from ingestor.alerts import Notifier  # noqa: E402

received = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        received.append({
            'path': self.path,
            'body': self.rfile.read(length).decode(),
            'headers': dict(self.headers),
        })
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'ok')

    def log_message(self, *args):
        pass


server = HTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f'http://127.0.0.1:{server.server_port}/buitjes'

event = evaluate(wet_at(NOW), rule, NOW)
check('json delivery reports success', Notifier(url, 'json').send(event, NOW) is True)
payload = _json.loads(received[-1]['body'])
check('json body carries the numbers',
      payload['location'] == 'home' and payload['peak_mm_h'] == 1.2
      and payload['onset'] == NOW + 600, payload)

check('ntfy delivery reports success',
      Notifier(url, 'ntfy', 'Bearer tk_test').send(event, NOW) is True)
check('ntfy sends a plain-text body', '1.2 mm/h' in received[-1]['body'], received[-1]['body'])
check('ntfy sets the title header', 'home' in received[-1]['headers'].get('Title', ''))
check('auth header is passed through',
      received[-1]['headers'].get('Authorization') == 'Bearer tk_test')

server.shutdown()
check('an unreachable webhook fails softly', Notifier(url, 'json').send(event, NOW) is False)

print('config: rules must name a published location')
os.environ.update({
    'KNMI_API_KEY': 'x' * 40,
    'WIDGET_LOCATIONS': 'home:52.09:5.12',
    'ALERT_RULES': 'home:0.5:60',
})
sys.modules.pop('ingestor.config', None)
from ingestor.config import Config  # noqa: E402

check('a rule for a published location is accepted', len(Config.from_env().alert_rules) == 1)

os.environ['ALERT_RULES'] = 'nowhere:0.5:60'
try:
    Config.from_env()
    check('a rule for an unknown location is refused', False, '(accepted)')
except SystemExit as error:
    check('a rule for an unknown location is refused', 'nowhere' in str(error), str(error))

os.environ['ALERT_RULES'] = 'home:not-a-number:60'
try:
    Config.from_env()
    check('an unparseable rule is refused at startup', False, '(accepted)')
except SystemExit:
    check('an unparseable rule is refused at startup', True)

print('stall: one alert per stall, one when it clears')
# The failure this guards is the same one the rain rules guard, from the other
# side: an alarm that repeats every minute for a four-hour KNMI outage gets
# muted, and then the next outage goes unnoticed.
from ingestor.alerts import FallbackWatch, StallWatch  # noqa: E402


class Collecting:
    def __init__(self):
        self.sent = []

    def deliver(self, title, body, tags='cloud_with_rain', payload=None):
        self.sent.append((title, body, tags))
        return True


sent = Collecting()
watch = StallWatch(sent, threshold=1800)

watch.check(NOW)
check('silent before the clock is started', sent.sent == [])

watch.cycle(NOW)
watch.check(NOW + 1799)
check('silent under the threshold', sent.sent == [])

watch.check(NOW + 1800)
check('alerts at the threshold', len(sent.sent) == 1, sent.sent)
check('the alert says the forecast stalled', 'stalled' in sent.sent[0][0].lower(), sent.sent[0])

watch.check(NOW + 3600)
watch.check(NOW + 7200)
check('still exactly one alert for one stall', len(sent.sent) == 1, sent.sent)

watch.cycle(NOW + 7300)
check('a recovery notice on the next cycle', len(sent.sent) == 2, sent.sent)
check('the recovery says how long it was quiet',
      '121 min' in sent.sent[1][1], sent.sent[1])


print()
print('fallback watch')

# The stand-in working is exactly what silences the stall watch — a published
# stand-in counts as progress — so a KNMI outage the fallback covers pushes
# nothing at all without this. That is how the 24-hour outage of 2026-09-07
# passed in silence.
fb = Collecting()
fw = FallbackWatch(fb)
DATASET = 'radar_forecast + uwcw-ha-det-nl-s1'

fw.restored(NOW, 'seamless')
check('silent if it never said the opposite', fb.sent == [], fb.sent)

fw.engaged(NOW, DATASET, 74615)
check('the handover is announced once', len(fb.sent) == 1, fb.sent)
check('and names what took over', DATASET in fb.sent[0][1], fb.sent[0])
check('and how long the primary had been quiet', '1243 min' in fb.sent[0][1], fb.sent[0])
check('and warns that the spread is gone', 'spread' in fb.sent[0][1], fb.sent[0])

# Latched: the stand-in republishes every five minutes for as long as KNMI is
# down, and a message per cycle would be a notification every five minutes.
fw.engaged(NOW + 300, DATASET, 74915)
fw.engaged(NOW + 3600, DATASET, 78215)
check('and not once per republished cycle', len(fb.sent) == 1, fb.sent)

fw.restored(NOW + 7200, 'seamless_precipitation_ensemble_forecast_members')
check('the way back is announced too', len(fb.sent) == 2, fb.sent)
check('and says how long the stand-in was on air',
      '120 min' in fb.sent[1][1], fb.sent[1])
check('and that the spread is back', 'spread is back' in fb.sent[1][1].lower(), fb.sent[1])

fw.restored(NOW + 9000, 'seamless')
check('and only once for one recovery', len(fb.sent) == 2, fb.sent)

# A second outage after a recovery has to speak again, or the watch is useful
# exactly once per process.
fw.engaged(NOW + 10000, DATASET, 2000)
check('a later outage speaks again', len(fb.sent) == 3, fb.sent)

# An outage with no known primary reference — nothing ingested yet — still
# says something rather than printing a bare "None".
bare = Collecting()
FallbackWatch(bare).engaged(NOW, DATASET, None)
check('an unknown quiet time still reads as a sentence',
      'None' not in bare.sent[0][1] and 'stopped publishing' in bare.sent[0][1],
      bare.sent[0])

# KNMI publishing files the ingestor cannot read is not KNMI being quiet, and
# the message has to say so: on 2026-12-08 "quiet for 31 min" pointed at KNMI
# while the fix was a format change here.
odd = Collecting()
FallbackWatch(odd).engaged(NOW, DATASET, 1909, unreadable='KNMI_PYSTEPS_BLEND_ENS_202612081305.nc',
                           problem='ImplausibleCycle: radar check: the first step holds 9.52x')
text = odd.sent[0][1]
check('an unreadable primary is not called quiet', 'quiet' not in text, text)
check('and names the file it could not read',
      'KNMI_PYSTEPS_BLEND_ENS_202612081305.nc' in text and 'format change' in text, text)
check('and still says how long since the last usable cycle', '31 min' in text, text)
check('and why it was refused', '9.52x' in text, text)

# 2026-12-09: the file read fine and the radar check refused it, and "Most
# likely a format change" sent the reader looking for one that was not there.
refused = Collecting()
FallbackWatch(refused).engaged(
    NOW, DATASET, 1907, unreadable='KNMI_PYSTEPS_BLEND_ENS_202612091830.nc',
    problem='ImplausibleCycle: radar check: the first step holds 7.28x the rain the radar '
            'saw (limit 0.25-4x); drifted there from 6.61x on the cycle before',
    refused=True)
text = refused.sent[0][1]
check('a refused cycle is not blamed on the format', 'format' not in text, text)
check('it says the files read fine and the radar check refused them',
      'read fine' in text and 'radar check turned them down' in text, text)
check('and keeps the guard\'s reason', 'drifted there from 6.61x' in text, text)
check('and says what it waits for', 'agree again' in text, text)

watch.cycle(NOW + 7600)
watch.check(NOW + 7600)
check('no second recovery, and the latch re-armed', len(sent.sent) == 2, sent.sent)

watch.check(NOW + 7600 + 1800)
check('a later stall alerts again', len(sent.sent) == 3, sent.sent)


class Failing:
    def __init__(self):
        self.attempts = 0

    def deliver(self, title, body, tags='cloud_with_rain', payload=None):
        self.attempts += 1
        return False


# Deliberately unlike a rain rule, which retries. A stall lasts hours, and
# re-attempting a dead webhook every minute until the weather changes is the
# behaviour this module exists to avoid.
failing = Failing()
stubborn = StallWatch(failing, threshold=1800)
stubborn.cycle(NOW)
for minute in range(30, 240, 1):
    stubborn.check(NOW + minute * 60)
check('a failed delivery is not retried every cycle', failing.attempts == 1,
      f'{failing.attempts} attempts')

print('stall: built from the webhook alone, not from the rules')


def reread():
    """Config.from_env against whatever os.environ currently says."""
    sys.modules.pop('ingestor.config', None)
    import importlib
    return importlib.import_module('ingestor.config').Config.from_env()


os.environ.pop('ALERT_RULES', None)
os.environ['ALERT_WEBHOOK_URL'] = 'http://example.invalid/rain'
config = reread()
check('no rain rules still gets a stall watch', StallWatch.from_config(config) is not None)
check('and no alert runner', AlertRunner.from_config(config) is None)
check('with no STALL_WEBHOOK_URL it falls back to the rain one',
      config.stall_webhook == 'http://example.invalid/rain')

# The separation this exists for: a stall goes to its own topic, and the rain
# rules keep theirs. Sharing one URL was the earlier behaviour and is still
# reachable by leaving STALL_WEBHOOK_URL unset, above.
print('stall: its own webhook, format and auth')
os.environ['STALL_WEBHOOK_URL'] = 'http://ntfy/alerts'
os.environ['STALL_ALERT_FORMAT'] = 'ntfy'
os.environ['STALL_WEBHOOK_AUTH'] = 'Bearer tk_stall'
os.environ['ALERT_FORMAT'] = 'json'
os.environ['ALERT_WEBHOOK_AUTH'] = 'Bearer tk_rain'
config = reread()
watch = StallWatch.from_config(config)
check('stall takes its own url', watch.notifier.url == 'http://ntfy/alerts')
check('stall takes its own format', watch.notifier.format == 'ntfy')
check('stall takes its own auth', watch.notifier.auth == 'Bearer tk_stall')
check('the rain settings are untouched',
      config.alert_format == 'json' and config.alert_auth == 'Bearer tk_rain'
      and config.alert_webhook == 'http://example.invalid/rain')

# A webhook for the stall and nothing for the rain: the reader who only wants
# to know when the pipeline dies.
os.environ.pop('ALERT_WEBHOOK_URL', None)
os.environ.pop('ALERT_WEBHOOK_AUTH', None)
config = reread()
check('stall works with no rain webhook at all',
      StallWatch.from_config(config) is not None)

os.environ['STALL_ALERT_FORMAT'] = 'smoke-signal'
try:
    reread()
    check('a bad stall format is refused at startup', False, '(accepted)')
except SystemExit as error:
    check('a bad stall format is refused at startup',
          'STALL_ALERT_FORMAT' in str(error), str(error))
os.environ['STALL_ALERT_FORMAT'] = 'ntfy'

os.environ['STALL_ALERT_SECONDS'] = '0'
check('zero disables it', StallWatch.from_config(reread()) is None)

# The fallback watch inherits the stall family, because it is the same kind of
# news — the pipeline, not the weather — and usually wants the same topic.
print('fallback: inherits the stall settings, and can be split off')
config = reread()
fw = FallbackWatch.from_config(config)
check('it rides on the stall webhook by default',
      fw is not None and fw.notifier.url == 'http://ntfy/alerts')
check('and the stall format and auth with it',
      fw.notifier.format == 'ntfy' and fw.notifier.auth == 'Bearer tk_stall')
check('a stall switched off does not switch this off too',
      config.stall_alert == 0 and FallbackWatch.from_config(config) is not None)

os.environ['FALLBACK_WEBHOOK_URL'] = 'http://ntfy/pipeline'
os.environ['FALLBACK_ALERT_FORMAT'] = 'json'
os.environ['FALLBACK_WEBHOOK_AUTH'] = 'Bearer tk_fb'
fw = FallbackWatch.from_config(reread())
check('but it can be split onto its own topic', fw.notifier.url == 'http://ntfy/pipeline')
check('with its own format', fw.notifier.format == 'json')
check('and its own auth', fw.notifier.auth == 'Bearer tk_fb')

os.environ['FALLBACK_ALERT_FORMAT'] = 'carrier-pigeon'
try:
    reread()
    check('a bad fallback format is refused at startup', False, '(accepted)')
except SystemExit as error:
    check('a bad fallback format is refused at startup',
          'FALLBACK_ALERT_FORMAT' in str(error), str(error))
os.environ['FALLBACK_ALERT_FORMAT'] = 'ntfy'

os.environ['FALLBACK_ALERT'] = '0'
check('zero disables it', FallbackWatch.from_config(reread()) is None)
os.environ['FALLBACK_ALERT'] = '1'

for key in ('STALL_WEBHOOK_URL', 'FALLBACK_WEBHOOK_URL'):
    os.environ.pop(key, None)
check('and with no webhook anywhere there is nothing to send to',
      FallbackWatch.from_config(reread()) is None)

print()
if failures:
    print(f'{len(failures)} failed: {", ".join(failures)}')
    sys.exit(1)
print('all alert tests passed')
