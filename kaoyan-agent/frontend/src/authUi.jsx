// R43 登录 / 注册 / 游客入口 + 修改密码
// CEP-20261122-02：邮箱绑定（EmailBindModal）+ 验证码找回密码（ForgotPasswordModal）
// FEAT-20261125-01/02：Turnstile 主通道 + 自托管 ALTCHA 兜底 + 游客/邀请码环境开关 + 60s 倒计时
import React, { useEffect, useState } from 'react'
import { Alert, Button, Checkbox, Input, Modal } from 'antd'
import { GraduationCap } from 'lucide-react'
import CaptchaWidget, { preloadTurnstileScript } from './components/CaptchaWidget'
import { fetchAuthConfig, kyForm, kyJson } from './lib/client'
import { clearGuestDeviceData } from './lib/guestStore'

const ERR = (e) => String(e?.message || e || '操作失败')

function useAuthConfig() {
  const [cfg, setCfg] = useState({ allow_guest: false, require_invite: true, captcha: { enabled: true } })
  useEffect(() => {
    let alive = true
    fetchAuthConfig().then((j) => {
      if (!alive || !j || typeof j !== 'object') return
      setCfg({
        allow_guest: j.allow_guest === true,
        require_invite: j.require_invite !== false,
        captcha: j.captcha || { enabled: true },
      })
    }).catch(() => {})
    return () => { alive = false }
  }, [])
  return cfg
}

function useCooldown(seconds = 60) {
  const [left, setLeft] = useState(0)
  useEffect(() => {
    if (left <= 0) return undefined
    const t = setTimeout(() => setLeft((x) => Math.max(0, x - 1)), 1000)
    return () => clearTimeout(t)
  }, [left])
  return [left, () => setLeft(seconds), () => setLeft(0)]
}

async function postForm(path, body, auth = false) {
  return kyForm(path, body, { auth })
}

function _isJavaJwt(val) {
  return Boolean(val && !val.startsWith('t:') && !val.startsWith('g1.') && !val.startsWith('d:') && val.split('.').length === 3)
}

async function saveAuth(d, { clearGuestDid = '' } = {}) {
  try {
    const tok = String(d.token || d.accessToken || '')
    const rawRole = String(d.tier || d.role || d.user?.role || 'user').toLowerCase()
    const normTier = rawRole === 'super_admin' ? 'admin' : rawRole
    localStorage.setItem('ky_token', tok)
    if (_isJavaJwt(tok)) localStorage.setItem('ky_platform_jwt', tok)
    localStorage.setItem('ky_name', d.name || d.user?.name || '')
    localStorage.setItem('ky_tier', normTier)
    sessionStorage.removeItem('ky_gate')
  } catch { /* ignore private-mode quota errors */ }
  if (clearGuestDid) {
    await clearGuestDeviceData(clearGuestDid, { rotateDevice: false, clearCookie: false })
  }
  location.reload()
}

function LoginForm({ deviceId, onDone, allowGuest = false }) {
  const [u, setU] = useState('')
  const [p, setP] = useState('')
  const [migrate, setMigrate] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [forgot, setForgot] = useState(false)
  const submit = async (e) => {
    e?.preventDefault()
    if (!u.trim() || !p) { setErr('请输入邮箱或用户名与密码'); return }
    setBusy(true); setErr('')
    const sendDid = (allowGuest && migrate && deviceId) ? deviceId : ''
    try {
      // Single-SSOT cutover: authenticate exclusively against Java MySQL (/api/v2/auth/login).
      const resp = await fetch('/api/v2/auth/login', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: u.trim(), password: p }),
      })
      const body = await resp.json().catch(() => ({}))
      if (!resp.ok) {
        throw new Error(body?.message || body?.detail || `登录失败（${resp.status}）`)
      }
      const rawRole = String(body?.user?.role || 'USER').toLowerCase()
      const d = {
        token: body.accessToken,
        name: body?.user?.name || u.trim(),
        role: rawRole === 'super_admin' ? 'admin' : rawRole,
        tier: rawRole === 'super_admin' ? 'admin' : rawRole,
      }
      if (sendDid && d.token) {
        try {
          await fetch('/api/auth/migrate-device', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/x-www-form-urlencoded',
              'X-Client-Id': d.token,
            },
            body: new URLSearchParams({ device_id: sendDid }).toString(),
          })
        } catch { /* non-blocking guest migration */ }
      }
      if (onDone) onDone(d, { clearGuestDid: sendDid }); else await saveAuth(d, { clearGuestDid: sendDid })
    } catch (e2) { setErr(ERR(e2)) } finally { setBusy(false) }
  }
  return (
    <form className="ky-auth-form" onSubmit={submit}>
      <Input size="large" type="text" placeholder="邮箱或用户名" autoComplete="username"
             value={u} onChange={(e) => setU(e.target.value)} />
      <Input.Password size="large" placeholder="密码" autoComplete="current-password"
                      value={p} onChange={(e) => setP(e.target.value)} />
      {allowGuest && deviceId ? (
        <Checkbox checked={migrate} onChange={(e) => setMigrate(e.target.checked)}>
          同时把当前设备的游客会话导入此账号（公用电脑请勿勾选）
        </Checkbox>
      ) : null}
      {err ? <Alert type="error" showIcon message={err} /> : null}
      <Button type="primary" size="large" htmlType="submit" block loading={busy}>
        登录
      </Button>
      <Button type="link" size="small" onClick={() => setForgot(true)}>
        忘记密码？
      </Button>
      <ForgotPasswordModal open={forgot} onClose={() => setForgot(false)} />
    </form>
  )
}

function RegisterForm({ deviceId, onDone, authConfig }) {
  const allowGuest = authConfig?.allow_guest === true
  const requireInvite = authConfig?.require_invite !== false
  const captchaEnabled = authConfig?.captcha?.enabled !== false
  const [code, setCode] = useState('')
  const [p, setP] = useState('')
  const [p2, setP2] = useState('')
  const [em, setEm] = useState('')
  const [emailCode, setEmailCode] = useState('')
  const [emSent, setEmSent] = useState(false)
  const [captchaPayload, setCaptchaPayload] = useState('')
  const [captchaReset, setCaptchaReset] = useState(0)
  const [cooldown, startCooldown] = useCooldown(60)
  const [migrate, setMigrate] = useState(true)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const sendEmailCode = async () => {
    setErr('')
    if (!em.trim()) { setErr('请填写邮箱'); return }
    if (captchaEnabled && !captchaPayload) { setErr('请先完成人机安全验证'); return }
    setBusy(true)
    try {
      await postForm('/api/account/email/register-code', {
        email: em.trim(),
        captcha_payload: captchaPayload,
      })
      setEmSent(true)
      startCooldown()
      if (captchaEnabled) setCaptchaReset((n) => n + 1)
    } catch (e2) {
      setErr(ERR(e2))
      if (captchaEnabled) setCaptchaReset((n) => n + 1)
    } finally { setBusy(false) }
  }
  const submit = async (e) => {
    e?.preventDefault()
    if (requireInvite && !code.trim()) { setErr('请填写邀请码'); return }
    if (!em.trim()) { setErr('请填写邮箱'); return }
    if (p.length < 8) { setErr('密码至少 8 位'); return }
    if (p !== p2) { setErr('两次输入的密码不一致'); return }
    if (!emailCode.trim()) { setErr('请先获取并填写邮箱验证码'); return }
    if (captchaEnabled && !emSent && !captchaPayload) { setErr('请先完成人机安全验证'); return }
    setBusy(true); setErr('')
    const sendDid = (allowGuest && migrate && deviceId) ? deviceId : ''
    try {
      const d = await postForm('/api/auth/register', {
        password: p, invite_code: code.trim(),
        email: em.trim(), email_code: emailCode.trim(),
        captcha_payload: captchaPayload,
        device_id: sendDid,
      })
      if (onDone) onDone(d, { clearGuestDid: sendDid }); else await saveAuth(d, { clearGuestDid: sendDid })
    } catch (e2) {
      setErr(ERR(e2))
      if (captchaEnabled) setCaptchaReset((n) => n + 1)
    } finally { setBusy(false) }
  }
  return (
    <form className="ky-auth-form" onSubmit={submit}>
      {requireInvite ? (
        <Input size="large" placeholder="邀请码（如 ABCDE-FGHJK）"
               value={code} onChange={(e) => setCode(e.target.value)} />
      ) : null}
      <Input size="large" type="email" placeholder="邮箱（作为登录账号与密码找回凭证）"
             autoComplete="email" value={em} onChange={(e) => setEm(e.target.value)} />
      <Input.Password size="large" placeholder="密码（至少 8 位）"
                      autoComplete="new-password" value={p}
                      onChange={(e) => setP(e.target.value)} />
      <Input.Password size="large" placeholder="再输一次密码"
                      autoComplete="new-password" value={p2}
                      onChange={(e) => setP2(e.target.value)} />
      {captchaEnabled ? (
        <CaptchaWidget authConfig={authConfig} onChange={setCaptchaPayload} resetKey={captchaReset} />
      ) : null}
      <Button block onClick={sendEmailCode} disabled={cooldown > 0} loading={busy && !emSent}>
        {cooldown > 0 ? `重新发送验证码 (${cooldown}s)` : (emSent ? '重新发送邮箱验证码' : '发送邮箱验证码')}
      </Button>
      {emSent ? (
        <Input size="large" placeholder="邮箱验证码（10 分钟内有效）" value={emailCode}
               onChange={(e) => setEmailCode(e.target.value)} />
      ) : null}
      {allowGuest && deviceId ? (
        <Checkbox checked={migrate} onChange={(e) => setMigrate(e.target.checked)}>
          把这台设备的游客会话带到账号
        </Checkbox>
      ) : null}
      {err ? <Alert type="error" showIcon message={err} /> : null}
      <Button type="primary" size="large" htmlType="submit" block loading={busy}>
        邮箱注册并登录
      </Button>
    </form>
  )
}

function AuthCard({ deviceId, onDone, onGuest, initialTab = 'login', authConfig }) {
  const allowGuest = authConfig?.allow_guest === true && typeof onGuest === 'function'
  const validInit = initialTab === 'register' ? 'register' : 'login'
  const [tab, setTab] = useState(validInit)
  const [switchSeq, setSwitchSeq] = useState(0)
  const regLabel = authConfig?.require_invite === false ? '邮箱注册' : '邮箱注册（邀请码）'
  const items = [
    { key: 'login', label: '邮箱登录' },
    { key: 'register', label: regLabel },
  ]
  const activeTab = items.some((x) => x.key === tab) ? tab : 'login'
  const handleTab = (nextKey) => {
    setTab(nextKey)
    setSwitchSeq((n) => n + 1)
  }
  return (
    <div className="ky-auth-card-inner">
      <div className="ky-auth-seg" role="tablist" aria-label="身份认证方式">
        {items.map((it) => (
          <button
            key={it.key}
            type="button"
            role="tab"
            aria-selected={activeTab === it.key}
            className={`ky-auth-segbtn ${activeTab === it.key ? 'is-active' : ''}`}
            onClick={() => handleTab(it.key)}
          >
            {it.label}
          </button>
        ))}
      </div>
      {activeTab === 'login' ? (
        <>
          <LoginForm key={`login-${switchSeq}`} deviceId={deviceId} allowGuest={authConfig?.allow_guest === true} onDone={onDone} />
          {allowGuest ? (
            <div className="ky-gate-guest-wrap">
              <div className="ky-gate-guest-sep"><span>或免注册体验</span></div>
              <GuestEntry key={`guest-${switchSeq}`} deviceId={deviceId} authConfig={authConfig} onGuest={onGuest} />
            </div>
          ) : null}
        </>
      ) : null}
      {activeTab === 'register' ? (
        <RegisterForm key={`register-${switchSeq}`} deviceId={deviceId} onDone={onDone} authConfig={authConfig} />
      ) : null}
    </div>
  )
}

function GuestEntry({ deviceId, authConfig, onGuest }) {
  const captchaEnabled = authConfig?.captcha?.enabled !== false
  const [captchaPayload, setCaptchaPayload] = useState('')
  const [captchaReset, setCaptchaReset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const enter = async () => {
    setErr('')
    if (!deviceId) { setErr('本机设备标识不可用，请刷新页面重试'); return }
    if (captchaEnabled && !captchaPayload) { setErr('请先完成人机安全验证'); return }
    setBusy(true)
    try {
      await postForm('/api/guest/session', {
        device_id: deviceId,
        captcha_payload: captchaPayload,
      })
      sessionStorage.setItem('ky_gate', 'guest')
      onGuest?.()
    } catch (e2) {
      setErr(ERR(e2))
      setCaptchaReset((n) => n + 1)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="ky-gate-guest">
      {captchaEnabled ? (
        <CaptchaWidget authConfig={authConfig} onChange={setCaptchaPayload}
                       resetKey={captchaReset} />
      ) : null}
      <Button size="large" block loading={busy} onClick={enter}>
        以游客身份继续
      </Button>
      {err ? <Alert type="error" showIcon message={err} /> : null}
    </div>
  )
}

export function AuthGate({ deviceId, onGuest }) {
  const authConfig = useAuthConfig()
  const allowGuest = authConfig?.allow_guest === true
  useEffect(() => {
    if (authConfig?.captcha?.provider === 'turnstile' && authConfig?.captcha?.site_key) {
      preloadTurnstileScript().catch(() => {})
    }
  }, [authConfig?.captcha?.provider, authConfig?.captcha?.site_key])
  return (
    <div className="ky-gate">
      <div className="ky-gate-card ky-gate-split">
        <div className="ky-gate-showcase">
          <div className="ky-gate-showcase-top">
            <div className="ky-gate-brand"><GraduationCap size={22} className="ky-ic" /></div>
            <div>
              <div className="ky-gate-showcase-name">考研问答 · 研招智能分析</div>
              <div className="ky-gate-showcase-tag">全国院校可查 · 数据可溯源 · 支持手机</div>
            </div>
          </div>
          <div className="ky-gate-showcase-body">
            <h2 className="ky-gate-headline">精准查校 · 科学择校<br />多路径直达研招数据</h2>
            <div className="ky-gate-divider" />
            <p className="ky-gate-showcase-desc">
              覆盖院校复试线与招生计划直查、MCDA 冲稳保推荐、2027 新开与改考动向、08* 分数线预测及自由政策对比。
            </p>
          </div>
        </div>
        <div className="ky-gate-panel">
          <h1 className="ky-gate-title">欢迎使用考研问答</h1>
          <p className="ky-gate-sub">
            {allowGuest ? '登录、注册或直接在下方以游客身份继续' : '登录或注册账号以开始使用'}
          </p>
          <AuthCard deviceId={deviceId} authConfig={authConfig} onGuest={onGuest} />
          <p className="ky-gate-note">
            {allowGuest
              ? (authConfig.require_invite
                  ? '游客会话仅保存在本机；注册需邀请码与邮箱验证，登录后会话可跨设备查看。'
                  : '游客会话仅保存在本机；注册需完成邮箱与安全验证，登录后会话可跨设备查看。')
              : (authConfig.require_invite
                  ? '支持邮箱或用户名登录；注册需填写邀请码并完成邮箱安全验证。早期账号可直接用用户名登录。'
                  : '注册后可用邮箱或用户名登录，登录后会话可跨设备查看。')}
          </p>
        </div>
      </div>
    </div>
  )
}

export function AuthModal({ open, deviceId, onClose, onDone, initialTab = 'login' }) {
  const authConfig = useAuthConfig()
  useEffect(() => {
    if (open && authConfig?.captcha?.provider === 'turnstile' && authConfig?.captcha?.site_key) {
      preloadTurnstileScript().catch(() => {})
    }
  }, [open, authConfig?.captcha?.provider, authConfig?.captcha?.site_key])
  return (
    <Modal open={open} onCancel={onClose} footer={null}
           title={null} destroyOnClose width={440} zIndex={1050} centered>
      <div className="ky-auth-modal-head">
        <div className="ky-gate-brand"><GraduationCap size={18} className="ky-ic" /></div>
        <div>
          <div style={{ fontSize: 16, fontWeight: 700, color: 'var(--ky-text)' }}>登录 / 注册</div>
          <div style={{ fontSize: 12, color: 'var(--ky-text-dim)' }}>登录后可跨设备同步会话与个人记忆</div>
        </div>
      </div>
      <AuthCard deviceId={deviceId} initialTab={initialTab} authConfig={authConfig} onDone={async (d, meta) => {
        onClose?.()
        if (onDone) onDone(d, meta); else await saveAuth(d, meta)
      }} />
    </Modal>
  )
}

export function GuestRenewModal({ open, deviceId, expired = false, onSuccess, onCancel, onOpenAuth }) {
  const authConfig = useAuthConfig()
  const captchaEnabled = authConfig?.captcha?.enabled !== false
  const [captchaPayload, setCaptchaPayload] = useState('')
  const [captchaReset, setCaptchaReset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  useEffect(() => {
    if (open) {
      setErr('')
      setCaptchaPayload('')
      setCaptchaReset((n) => n + 1)
    }
  }, [open])
  const renew = async () => {
    setErr('')
    if (!deviceId) { setErr('设备标识不可用，请刷新页面'); return }
    if (captchaEnabled && !captchaPayload) { setErr('请先完成人机安全验证'); return }
    setBusy(true)
    try {
      await postForm('/api/guest/session', {
        device_id: deviceId,
        captcha_payload: captchaPayload,
      })
      sessionStorage.setItem('ky_gate', 'guest')
      onSuccess?.()
    } catch (e2) {
      setErr(ERR(e2))
      setCaptchaReset((n) => n + 1)
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal
      open={open}
      onCancel={() => onCancel?.()}
      footer={null}
      title={expired ? '游客会话已过期（原地续期）' : '请完成安全验证后继续'}
      width={420}
      zIndex={1060}
      centered
      destroyOnClose
    >
      <div className="ky-auth-form" style={{ paddingTop: 4 }}>
        <p style={{ margin: '0 0 8px', color: 'var(--ky-text-dim)', fontSize: 13 }}>
          验证通过后将自动恢复同一设备的游客云端存档与当前输入框草稿，无需刷新页面。
        </p>
        {captchaEnabled ? (
          <CaptchaWidget authConfig={authConfig} onChange={setCaptchaPayload} resetKey={captchaReset} />
        ) : null}
        {err ? <Alert type="error" showIcon message={err} /> : null}
        <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
          <Button type="primary" block loading={busy} onClick={renew}>
            验证并继续
          </Button>
          {onOpenAuth ? (
            <Button onClick={() => { onCancel?.(); onOpenAuth('register') }}>
              注册账号同步
            </Button>
          ) : null}
        </div>
      </div>
    </Modal>
  )
}

export function PasswordModal({ open, onClose }) {
  const [oldP, setOldP] = useState('')
  const [newP, setNewP] = useState('')
  const [newP2, setNewP2] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const submit = async (e) => {
    e?.preventDefault()
    if (newP.length < 8) { setErr('新密码至少 8 位'); return }
    if (newP !== newP2) { setErr('两次输入的新密码不一致'); return }
    setBusy(true); setErr('')
    try {
      const j = await kyForm('/api/auth/password', { old_password: oldP, new_password: newP }, { auth: true })
      localStorage.setItem('ky_token', j.token)
      setOldP(''); setNewP(''); setNewP2('')
      onClose?.()
    } catch (e2) { setErr(ERR(e2)) } finally { setBusy(false) }
  }
  return (
    <Modal open={open} onCancel={onClose} footer={null} title="修改密码" width={400} zIndex={1050}>
      <form className="ky-auth-form" onSubmit={submit}>
        <Input.Password size="large" placeholder="当前密码" value={oldP}
                        onChange={(e) => setOldP(e.target.value)} />
        <Input.Password size="large" placeholder="新密码（至少 8 位）" value={newP}
                        onChange={(e) => setNewP(e.target.value)} />
        <Input.Password size="large" placeholder="再输一次新密码" value={newP2}
                        onChange={(e) => setNewP2(e.target.value)} />
        {err ? <Alert type="error" showIcon message={err} /> : null}
        <Button type="primary" size="large" htmlType="submit" block loading={busy}>
          更新密码
        </Button>
      </form>
    </Modal>
  )
}

// CEP-20261122-02 + FEAT-20261125-01：邮箱绑定（含 60s 重发倒计时）
export function EmailBindModal({ open, onClose }) {
  const [em, setEm] = useState('')
  const [code, setCode] = useState('')
  const [sent, setSent] = useState(false)
  const [cooldown, startCooldown, resetCooldown] = useCooldown(60)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [done, setDone] = useState(false)
  const sendCode = async () => {
    setErr('')
    if (!em.trim()) { setErr('请填写邮箱'); return }
    setBusy(true)
    try {
      await postForm('/api/account/email/bind-request', { email: em.trim() }, true)
      setSent(true)
      startCooldown()
    } catch (e2) { setErr(ERR(e2)) } finally { setBusy(false) }
  }
  const submit = async (e) => {
    e?.preventDefault()
    if (!code.trim()) { setErr('请填写验证码'); return }
    setBusy(true); setErr('')
    try {
      const j = await postForm('/api/account/email/bind-confirm',
        { email: em.trim(), code: code.trim() }, true)
      setDone(true)
      resetCooldown()
      onClose?.(j)
    } catch (e2) { setErr(ERR(e2)) } finally { setBusy(false) }
  }
  if (done) {
    return (
      <Modal open={open} onCancel={onClose} footer={null} title="绑定邮箱" width={400} zIndex={1050}>
        <Alert type="success" showIcon message="邮箱绑定成功" />
      </Modal>
    )
  }
  return (
    <Modal open={open} onCancel={onClose} footer={null} title="绑定邮箱" width={400} zIndex={1050}>
      <form className="ky-auth-form" onSubmit={submit}>
        <Input size="large" type="email" placeholder="你的邮箱"
               value={em} onChange={(e) => setEm(e.target.value)} />
        <Button block onClick={sendCode} disabled={cooldown > 0} loading={busy && !sent}>
          {cooldown > 0 ? `重新发送 (${cooldown}s)` : (sent ? '重新发送验证码' : '发送验证码')}
        </Button>
        {sent ? (
          <>
            <Input size="large" placeholder="邮箱验证码（10 分钟内有效）" value={code}
                   onChange={(e) => setCode(e.target.value)} />
            {err ? <Alert type="error" showIcon message={err} /> : null}
            <Button type="primary" size="large" htmlType="submit" block loading={busy}>
              确认绑定
            </Button>
          </>
        ) : err ? <Alert type="error" showIcon message={err} /> : null}
      </form>
    </Modal>
  )
}

// CEP-20261122-02 + FEAT-20261125-01：验证码找回密码（ALTCHA + 60s 重发倒计时）
export function ForgotPasswordModal({ open, onClose }) {
  const authConfig = useAuthConfig()
  const captchaEnabled = authConfig?.captcha?.enabled !== false
  const [em, setEm] = useState('')
  const [code, setCode] = useState('')
  const [p, setP] = useState('')
  const [p2, setP2] = useState('')
  const [sent, setSent] = useState(false)
  const [captchaPayload, setCaptchaPayload] = useState('')
  const [captchaReset, setCaptchaReset] = useState(0)
  const [cooldown, startCooldown, resetCooldown] = useCooldown(60)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [done, setDone] = useState(false)
  const sendCode = async () => {
    setErr('')
    if (!em.trim()) { setErr('请填写邮箱'); return }
    if (captchaEnabled && !captchaPayload) { setErr('请先完成人机安全验证'); return }
    setBusy(true)
    try {
      await postForm('/api/account/password/reset-request', {
        email: em.trim(),
        captcha_payload: captchaPayload,
      })
      setSent(true)     // 响应与邮箱归属无关（防枚举），前端统一提示
      startCooldown()
      if (captchaEnabled) setCaptchaReset((n) => n + 1)
    } catch (e2) {
      setErr(ERR(e2))
      if (captchaEnabled) setCaptchaReset((n) => n + 1)
    } finally { setBusy(false) }
  }
  const submit = async (e) => {
    e?.preventDefault()
    if (!code.trim()) { setErr('请填写邮箱验证码'); return }
    if (p.length < 8) { setErr('新密码至少 8 位'); return }
    if (p !== p2) { setErr('两次输入的密码不一致'); return }
    setBusy(true); setErr('')
    try {
      await postForm('/api/account/password/reset-confirm',
        { email: em.trim(), code: code.trim(), new_password: p })
      setDone(true)
      resetCooldown()
    } catch (e2) { setErr(ERR(e2)) } finally { setBusy(false) }
  }
  if (done) {
    return (
      <Modal open={open} onCancel={onClose} footer={null} title="找回密码" width={400} zIndex={1050}>
        <Alert type="success" showIcon message="密码已重置，请用新密码登录" />
      </Modal>
    )
  }
  return (
    <Modal open={open} onCancel={onClose} footer={null} title="找回密码" destroyOnClose width={400} zIndex={1050}>
      <form className="ky-auth-form" onSubmit={submit}>
        <Input size="large" type="email" placeholder="账号绑定的邮箱"
               value={em} onChange={(e) => setEm(e.target.value)} />
        {captchaEnabled && cooldown === 0 ? (
          <CaptchaWidget authConfig={authConfig} onChange={setCaptchaPayload} resetKey={captchaReset} />
        ) : null}
        <Button block onClick={sendCode} disabled={cooldown > 0} loading={busy && !sent}>
          {cooldown > 0 ? `重新发送 (${cooldown}s)` : (sent ? '重新发送验证码' : '发送验证码')}
        </Button>
        {sent ? (
          <>
            <Input size="large" placeholder="邮箱验证码（如邮箱已绑定）" value={code}
                   onChange={(e) => setCode(e.target.value)} />
            <Input.Password size="large" placeholder="新密码（至少 8 位）" value={p}
                            onChange={(e) => setP(e.target.value)} />
            <Input.Password size="large" placeholder="再输一次新密码" value={p2}
                            onChange={(e) => setP2(e.target.value)} />
            {err ? <Alert type="error" showIcon message={err} /> : null}
            <Button type="primary" size="large" htmlType="submit" block loading={busy}>
              重置密码
            </Button>
          </>
        ) : err ? <Alert type="error" showIcon message={err} /> : null}
      </form>
    </Modal>
  )
}
