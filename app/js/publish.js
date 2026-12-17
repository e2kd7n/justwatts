// Publishing a ride: its kind, category and name. Twin of server/justwatts/publish.py (tests/test_publish.py
// checks they agree). Workouts and free rides are indoor rides; courses and open-world rides are virtual.
import { summarize } from './core.js';

export const INDOOR = 'indoor', VIRTUAL = 'virtual';
const DEFAULT_NAMES = ['', 'Just Watts ride', 'Just ride'];
// Workout categories by %FTP (lower bound). Sweet Spot sits across Coggan Z3/Z4, so these are not ZONES.
const BANDS = [[1.21, 'Anaerobic'], [1.06, 'VO2max'], [0.95, 'Threshold'], [0.84, 'Sweet Spot'], [0.76, 'Tempo'], [0.56, 'Endurance'], [0, 'Recovery']];
const SHARE = { Anaerobic: 0.04, VO2max: 0.08, Threshold: 0.15, 'Sweet Spot': 0.20, Tempo: 0.20 };

const onCourse = s => !!s.length && s[s.length - 1].length > 8;
export const rideKind = r => (r.course || onCourse(r.samples || []) ? VIRTUAL : INDOOR);

export function category(r) {
  const s = r.samples || [], ftp = r.ftp;
  if (s.length < 300 || !ftp) return null;
  const t = Object.fromEntries(Object.keys(SHARE).map(k => [k, 0]));
  for (const x of s) { const band = BANDS.find(([lo]) => x[2] / ftp >= lo)[1]; if (band in t) t[band]++; }
  for (const [, band] of BANDS) if (band in SHARE && t[band] / s.length >= SHARE[band]) return band;
  return summarize(r).IF < 0.55 ? 'Recovery' : 'Endurance';
}

export function durationText(sec) {
  const m = Math.round(sec / 60);
  return m >= 60 ? `${Math.floor(m / 60)}h${String(m % 60).padStart(2, '0')}` : `${m} min`;
}

// {workout} {category} {duration} {kind}; a ride with no workout or course name falls back to "<category> <duration>".
export function rideName(r, template = '{workout}') {
  const s = r.samples || [], dur = s.length > 1 ? (s[s.length - 1][0] - s[0][0]) / 1000 : 0;
  const kind = rideKind(r) === VIRTUAL ? 'Virtual ride' : 'Indoor ride';
  const cat = category(r) || kind;
  let workout = String(r.name || '').trim(); if (DEFAULT_NAMES.includes(workout)) workout = '';
  const vals = { workout, category: cat, duration: durationText(dur), kind };
  const fallback = `${cat} ${vals.duration}`, tpl = template || '{workout}';
  if (!workout && tpl.includes('{workout}')) return fallback;
  let unknown = false;
  const filled = tpl.replace(/\{(\w+)\}/g, (m, k) => (k in vals ? vals[k] : (unknown = true, m)));
  const out = unknown ? workout : filled.replace(/^[\s\-·|]+|[\s\-·|]+$/g, '');  // an unknown {field}: just the workout name
  return out.slice(0, 120) || fallback;
}
