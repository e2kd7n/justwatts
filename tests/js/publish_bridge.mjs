// Test bridge for tests/test_publish.py: [{ride, template}] on stdin -> [{kind, category, name}].
import { rideKind, category, rideName } from '../../app/js/publish.js';

const chunks = [];
for await (const c of process.stdin) chunks.push(c);
const reqs = JSON.parse(Buffer.concat(chunks).toString('utf8'));
process.stdout.write(JSON.stringify(reqs.map(q => ({ kind: rideKind(q.ride), category: category(q.ride), name: rideName(q.ride, q.template) }))));
