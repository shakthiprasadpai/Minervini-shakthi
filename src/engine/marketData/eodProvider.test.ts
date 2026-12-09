import test from 'node:test';
import assert from 'node:assert/strict';
import zlib from 'node:zlib';
import { ingestBhavcopyText, parseCsvLine, unzipFirst, yahooTickerFor } from './eodProvider';

const CSV = [
  'TradDt,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,FinInstrmNm',
  '2026-11-25,INFY,EQ,1500,1520,1490,1510.5,1000,"INFOSYS LTD, THE"',
  '2026-11-25,INFY,BE,1,1,1,1,1,X',
  '2026-11-25,TCS,EQ,4000,4050,3990,4040,2000,TCS LTD',
  '2026-11-25,ZERO,EQ,0,0,0,0,0,BAD'
].join('\n');

test('parseCsvLine keeps quoted commas', () => {
  assert.deepEqual(parseCsvLine('a,"b,c",d'), ['a', 'b,c', 'd']);
});

test('ingest keeps only EQ rows with a close', () => {
  const index = new Map();
  assert.equal(ingestBhavcopyText(CSV, '2000-01-01', index), 2);
  assert.equal(index.get('INFY').get('2026-11-25').close, 1510.5);
  assert.equal(index.has('ZERO'), false);
});

test('ingest falls back to the filename date', () => {
  const index = new Map();
  ingestBhavcopyText(CSV.replaceAll('2026-11-25', ''), '2026-11-24', index);
  assert.ok(index.get('TCS').has('2026-11-24'));
});

function makeZip(name: string, content: string): Buffer {
  const raw = Buffer.from(content);
  const comp = zlib.deflateRawSync(raw);
  const nameBuf = Buffer.from(name);
  const local = Buffer.alloc(30); local.writeUInt32LE(0x04034b50, 0); local.writeUInt16LE(8, 8);
  local.writeUInt32LE(comp.length, 18); local.writeUInt32LE(raw.length, 22); local.writeUInt16LE(nameBuf.length, 26);
  const cd = Buffer.alloc(46); cd.writeUInt32LE(0x02014b50, 0); cd.writeUInt16LE(8, 10);
  cd.writeUInt32LE(comp.length, 20); cd.writeUInt32LE(raw.length, 24); cd.writeUInt16LE(nameBuf.length, 28); cd.writeUInt32LE(0, 42);
  const cdOffset = local.length + nameBuf.length + comp.length;
  const eocd = Buffer.alloc(22); eocd.writeUInt32LE(0x06054b50, 0); eocd.writeUInt16LE(1, 8); eocd.writeUInt16LE(1, 10);
  eocd.writeUInt32LE(cd.length + nameBuf.length, 12); eocd.writeUInt32LE(cdOffset, 16);
  return Buffer.concat([local, nameBuf, comp, cd, nameBuf, eocd]);
}

test('unzipFirst reads a deflated zip', () => {
  assert.equal(unzipFirst(makeZip('a.csv', CSV)), CSV);
});

test('yahooTickerFor maps index names and stock symbols', () => {
  assert.equal(yahooTickerFor('NIFTY 50', 'NSE'), '^NSEI');
  assert.equal(yahooTickerFor('Nifty Bank', 'NSE'), '^NSEBANK');
  assert.equal(yahooTickerFor('SENSEX', 'BSE'), '^BSESN');
  assert.equal(yahooTickerFor('INFY', 'NSE'), 'INFY.NS');
  assert.equal(yahooTickerFor('500325', 'BSE'), '500325.BO');
});
