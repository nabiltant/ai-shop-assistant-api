/* Runs app/device/extractor.js on an HTML fixture: node run_extract.js <extractorId> <url> <fixture.html> [jobJson]
 * Prints the Result JSON ({items, page_currency, blocked, ...}). */
'use strict';
const fs = require('fs');
const path = require('path');
const { makeDocument } = require('./fake_dom');

const [, , extractorId, url, file, jobJson] = process.argv;
global.document = makeDocument(fs.readFileSync(file, 'utf8'));
global.location = new URL(url);
const m = require(path.join(__dirname, '..', '..', 'app', 'device', 'extractor.js'));
const job = jobJson ? JSON.parse(jobJson) : {};
m.extract(extractorId, job).then((res) => {
  console.log(JSON.stringify(res));
  process.exit(0);
});
