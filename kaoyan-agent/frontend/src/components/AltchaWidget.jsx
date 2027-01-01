// FEAT-20261125-01 + R52：自托管 ALTCHA PoW 人机验证组件（独立静态 Web Worker + 主线程兜底 + Lucide 图标）。
import React, { useEffect, useRef, useState } from 'react'
import { kyPublic } from '../lib/client'
import { Check, Loader2, RotateCw } from 'lucide-react'

const _K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
])
const _rotr = (x, n) => (x >>> n) | (x << (32 - n))

function _sha256FallbackHex(str) {
  const bytes = new TextEncoder().encode(str)
  const bitLen = bytes.length * 8
  const padLen = ((bytes.length + 9 + 63) >> 6) << 6
  const buf = new Uint8Array(padLen)
  buf.set(bytes)
  buf[bytes.length] = 0x80
  const dv = new DataView(buf.buffer)
  dv.setUint32(padLen - 4, bitLen >>> 0, false)
  dv.setUint32(padLen - 8, Math.floor(bitLen / 0x100000000), false)
  let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a
  let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19
  const w = new Uint32Array(64)
  for (let i = 0; i < padLen; i += 64) {
    for (let t = 0; t < 16; t++) w[t] = dv.getUint32(i + t * 4, false)
    for (let t = 16; t < 64; t++) {
      const s0 = _rotr(w[t - 15], 7) ^ _rotr(w[t - 15], 18) ^ (w[t - 15] >>> 3)
      const s1 = _rotr(w[t - 2], 17) ^ _rotr(w[t - 2], 19) ^ (w[t - 2] >>> 10)
      w[t] = (w[t - 16] + s0 + w[t - 7] + s1) | 0
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7
    for (let t = 0; t < 64; t++) {
      const S1 = _rotr(e, 6) ^ _rotr(e, 11) ^ _rotr(e, 25)
      const ch = (e & f) ^ (~e & g)
      const tmp1 = (h + S1 + ch + _K[t] + w[t]) | 0
      const S0 = _rotr(a, 2) ^ _rotr(a, 13) ^ _rotr(a, 22)
      const maj = (a & b) ^ (a & c) ^ (b & c)
      const tmp2 = (S0 + maj) | 0
      h = g; g = f; f = e; e = (d + tmp1) | 0; d = c; c = b; b = a; a = (tmp1 + tmp2) | 0
    }
    h0 = (h0 + a) | 0; h1 = (h1 + b) | 0; h2 = (h2 + c) | 0; h3 = (h3 + d) | 0
    h4 = (h4 + e) | 0; h5 = (h5 + f) | 0; h6 = (h6 + g) | 0; h7 = (h7 + h) | 0
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7]
    .map((x) => (x >>> 0).toString(16).padStart(8, '0')).join('')
}

async function sha256Hex(str) {
  if (typeof window !== 'undefined' && window.crypto?.subtle) {
    const buf = await window.crypto.subtle.digest('SHA-256', new TextEncoder().encode(str))
    return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('')
  }
  return _sha256FallbackHex(str)
}

async function solveOnMain(salt, target, limit, isAlive) {
  const batch = window.crypto?.subtle ? 800 : 1200
  for (let start = 0; start <= limit; start += batch) {
    if (!isAlive()) return null
    const end = Math.min(limit, start + batch - 1)
    const jobs = []
    for (let n = start; n <= end; n++) {
      jobs.push(sha256Hex(`${salt}${n}`).then((hex) => (hex === target ? n : -1)))
    }
    const res = await Promise.all(jobs)
    const hit = res.find((n) => n >= 0)
    if (hit !== undefined) return hit
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
  throw new Error('验证计算超时，请重试')
}

function solveInWorker(salt, target, maxnumber, jobId, onWorker) {
  return new Promise((resolve, reject) => {
    if (typeof Worker === 'undefined') {
      reject(new Error('no-worker'))
      return
    }
    let w = null
    try {
      w = new Worker(new URL('../workers/altcha.worker.js', import.meta.url), { type: 'module' })
    } catch (e) {
      reject(e)
      return
    }
    if (onWorker) onWorker(w)
    w.onmessage = (ev) => {
      const d = ev.data || {}
      w.terminate()
      if (onWorker) onWorker(null)
      if (d.hit !== undefined) resolve(d.hit)
      else reject(new Error(d.error || 'Worker 验证失败'))
    }
    w.onerror = () => {
      w.terminate()
      if (onWorker) onWorker(null)
      reject(new Error('worker-runtime-error'))
    }
    w.postMessage({ jobId, salt, target, maxnumber })
  })
}

export default function AltchaWidget({ onChange, resetKey = 0, autoStart = false }) {
  const [status, setStatus] = useState('idle')
  const [errMsg, setErrMsg] = useState('')
  const jobRef = useRef(0)
  const workerRef = useRef(null)

  useEffect(() => () => {
    jobRef.current += 1
    if (workerRef.current) {
      try { workerRef.current.terminate() } catch {}
      workerRef.current = null
    }
  }, [])

  const runVerify = async () => {
    const myJob = ++jobRef.current
    setStatus('verifying')
    setErrMsg('')
    onChange?.('')
    try {
      const r = await kyPublic('/api/auth/captcha/challenge')
      const ch = await r.json()
      if (!r.ok || !ch.challenge || !ch.salt) {
        throw new Error(ch?.detail || '获取验证挑战失败')
      }
      const limit = Number(ch.maxnumber || 50000)
      const target = String(ch.challenge).toLowerCase()
      const salt = String(ch.salt)
      let hit = null
      try {
        hit = await solveInWorker(salt, target, limit, myJob, (w) => { workerRef.current = w })
      } catch {
        hit = await solveOnMain(salt, target, limit, () => jobRef.current === myJob)
      }
      if (hit == null || jobRef.current !== myJob) return
      const payload = btoa(JSON.stringify({
        algorithm: ch.algorithm || 'SHA-256',
        challenge: target,
        number: hit,
        salt,
        signature: ch.signature,
      }))
      setStatus('verified')
      onChange?.(payload)
    } catch (e) {
      if (jobRef.current !== myJob) return
      setStatus('error')
      setErrMsg(String(e?.message || '验证失败'))
      onChange?.('')
    }
  }

  useEffect(() => {
    jobRef.current += 1
    setStatus('idle')
    setErrMsg('')
    onChange?.('')
    if (autoStart) runVerify()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resetKey])

  return (
    <div className={`ky-altcha ky-altcha-${status}`} data-status={status}>
      <button type="button" className="ky-altcha-btn"
              disabled={status === 'verifying' || status === 'verified'}
              onClick={runVerify}>
        <span className="ky-altcha-box" aria-hidden="true">
          {status === 'verified' ? <Check size={12} className="ky-ic" />
            : status === 'verifying' ? <Loader2 size={12} className="ky-ic ky-ic-spin" /> : null}
        </span>
        <span className="ky-altcha-label">
          {status === 'idle' && '点击进行人机安全验证'}
          {status === 'verifying' && '正在进行本地安全校验…'}
          {status === 'verified' && '已通过安全验证（本地 PoW）'}
          {status === 'error' && (errMsg || '验证失败，点击重试')}
        </span>
      </button>
      {(status === 'verified' || status === 'error') && (
        <button type="button" className="ky-altcha-refresh" onClick={runVerify}
                title="重新验证" aria-label="重新验证">
          <RotateCw size={14} className="ky-ic" />
        </button>
      )}
    </div>
  )
}
