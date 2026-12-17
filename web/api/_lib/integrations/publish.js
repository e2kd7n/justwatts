// Publishing on the web functions: types per service, matching a ride to an activity already there, and
// recognising descriptions Just Watts wrote. Twin of server/justwatts/publish.py (matching) and strava.py (ours).
// Garmin Connect forwards a new activity to Strava, intervals.icu and TrainingPeaks within seconds, so every
// upload looks for a match first and updates it; a forwarded service waits for Garmin's copy instead of uploading.
'use strict';

const MATCH_S = 120;
const STRAVA_TYPE = { indoor: { sport_type: 'Ride', trainer: true }, virtual: { sport_type: 'VirtualRide', trainer: true } };
const INTERVALS_TYPE = { indoor: { type: 'Ride', trainer: true }, virtual: { type: 'VirtualRide', trainer: true } };
const GARMIN_TYPE = { indoor: { typeId: 25, typeKey: 'indoor_cycling', parentTypeId: 2 }, virtual: { typeId: 152, typeKey: 'virtual_ride', parentTypeId: 2 } };
const CREDIT = 'Recorded with Just Watts · https://justwatts.com';

// '2026-12-17T07:01:02Z', Garmin's '2026-12-17 07:01:02' (GMT), or epoch s/ms -> epoch ms
function parseTimeMs(v) {
  if (v == null || v === '') return null;
  if (typeof v === 'number') return Math.round(v > 1e11 ? v : v * 1000);
  let t = String(v).trim().replace(' ', 'T');
  if (!/[zZ]|[+-]\d\d:?\d\d$/.test(t)) t += 'Z';
  const ms = Date.parse(t);
  return Number.isFinite(ms) ? ms : null;
}

function matches(startMs, durS, cStart, cDur) {
  if (cStart == null || Math.abs(cStart - startMs) > MATCH_S * 1000) return false;
  if (durS && cDur) return Math.abs(cDur - durS) <= Math.max(120, 0.2 * durS);
  return true;
}

// candidates: [[id, startMs, durS]] -> the closest matching id, or null
function bestMatch(startMs, durS, candidates) {
  if (!startMs) return null;
  let best = null;
  for (const [id, st, d] of candidates) if (matches(startMs, durS, st, d) && (!best || Math.abs(st - startMs) < best[0])) best = [Math.abs(st - startMs), id];
  return best ? best[1] : null;
}

const ours = d => /(Recorded with Just Watts|Recorded with Just Watts · https:\/\/justwatts\.com)\s*$/.test(String(d || ''));
const kindOf = meta => (meta && meta.kind === 'virtual' ? 'virtual' : 'indoor');

module.exports = { MATCH_S, STRAVA_TYPE, INTERVALS_TYPE, GARMIN_TYPE, CREDIT, parseTimeMs, matches, bestMatch, ours, kindOf };
