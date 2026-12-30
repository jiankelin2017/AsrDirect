'use strict';
// 原子写文件：先写同目录临时文件，再 rename；Windows 上目标被读取时 rename 可能
// EPERM/EBUSY/EACCES，短重试后仍失败则清理临时文件并退化为直接覆写。
const fs = require('fs');

let _atomicErrAt = 0;

function sleepSync(ms) {
  try { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); }
  catch (e) { const t = Date.now(); while (Date.now() - t < ms) {} }
}

function writeFileAtomic(p, data, onErr) {
  const tmp = p + '.' + process.pid + '.tmp';
  let wrote = false;
  try { fs.writeFileSync(tmp, data, 'utf8'); wrote = true; } catch (e) {}
  if (wrote) {
    for (let i = 0; i < 12; i++) {
      try { fs.renameSync(tmp, p); return true; } catch (e) {
        const code = e && e.code;
        if (code !== 'EPERM' && code !== 'EBUSY' && code !== 'EACCES') break;
        sleepSync(3);
      }
    }
  }
  // 失败路径一律清掉临时文件，避免残留的旧/半截 tmp 被下一次 rename 误发布。
  try { fs.unlinkSync(tmp); } catch (e) {}
  try { fs.writeFileSync(p, data, 'utf8'); return true; } catch (e2) {
    const now = Date.now();
    if (now - _atomicErrAt > 10000) {
      _atomicErrAt = now;
      if (typeof onErr === 'function') onErr(e2);
    }
    return false;
  }
}

module.exports = { writeFileAtomic: writeFileAtomic, sleepSync: sleepSync };
