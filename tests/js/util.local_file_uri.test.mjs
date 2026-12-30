// Behavioural tests for `localFileUri` (static/util.js), the path -> URI
// normalizer FE-18 added. The reader used to build `file://${encodeURI(path)}`,
// which misparsed Windows drive letters and left `#`/`?` literal, so the native
// bridge rejected every local document.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { localFileUri } from '../../static/util.js';

test('posix paths become file:/// URIs with each segment encoded', () => {
  assert.equal(localFileUri('/home/me/Manual.pdf'), 'file:///home/me/Manual.pdf');
  assert.equal(localFileUri('/home/me/My Manual #2.pdf'), 'file:///home/me/My%20Manual%20%232.pdf');
  assert.equal(localFileUri('/home/me/q?x=1.pdf'), 'file:///home/me/q%3Fx%3D1.pdf');
});

test('windows drive paths keep the drive letter and normalize separators', () => {
  assert.equal(localFileUri('C:\\Docs\\Manual.pdf'), 'file:///C:/Docs/Manual.pdf');
  assert.equal(localFileUri('d:/roms/a b.zip'), 'file:///D:/roms/a%20b.zip');
  // `c:...` must never be read as the URI scheme `c:`.
  assert.ok(localFileUri('C:\\Docs\\Manual.pdf').startsWith('file:///C:/'));
});

test('unc shares name the host instead of a doubled slash', () => {
  assert.equal(localFileUri('\\\\server\\share\\a.pdf'), 'file://server/share/a.pdf');
});

test('relative and empty paths are refused so callers can fall back', () => {
  assert.equal(localFileUri(''), '');
  assert.equal(localFileUri('   '), '');
  assert.equal(localFileUri('Manual.pdf'), '');
  assert.equal(localFileUri('./Manual.pdf'), '');
});

test('an already-built file URI passes through untouched', () => {
  assert.equal(localFileUri('file:///home/me/a%20b.pdf'), 'file:///home/me/a%20b.pdf');
});
