import React, { Component, lazy, Suspense } from 'react'
import { Button, Input, Modal, message } from 'antd'

const FeedbackModal = lazy(() => import('./FeedbackModal'))
const SurveyModal = lazy(() => import('./SurveyModal'))
const ChatSettingsDrawer = lazy(() => import('./ChatSettingsDrawer'))
const ExamCalendarBoard = lazy(() => import('./ExamCalendarBoard'))
const BoomBustRadar = lazy(() => import('./BoomBustRadar'))
const PasswordModal = lazy(() => import('../authUi').then((m) => ({ default: m.PasswordModal })))
const EmailBindModal = lazy(() => import('../authUi').then((m) => ({ default: m.EmailBindModal })))
const GuestRenewModal = lazy(() => import('../authUi').then((m) => ({ default: m.GuestRenewModal })))

class LazyModalBoundary extends Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false }
  }
  static getDerivedStateFromError() {
    return { hasError: true }
  }
  componentDidCatch() {
    if (this.props.onError) this.props.onError()
    message.error('弹窗资源加载失败，请刷新页面重试')
  }
  render() {
    if (this.state.hasError) return null
    return this.props.children
  }
}

export default function ModalHost({
  panelOpen,
  setPanelOpen,
  isMobile,
  sec,
  setSec,
  mDetail,
  setMDetail,
  dark,
  setDark,
  density,
  setDensity,
  autoCite,
  setAutoCite,
  effort,
  updateEffort,
  mem,
  memText,
  setMemText,
  memBusy,
  addMemory,
  delMemory,
  clearMemory,
  authName,
  tier,
  limitsInfo,
  pwdOpen,
  setPwdOpen,
  emailOpen,
  setEmailOpen,
  doLogout,
  onOpenAuth,
  resetUiPrefs,
  feedbackUrl,
  clearGuestLocal,
  feedbackOpen,
  setFeedbackOpen,
  surveyOpen,
  setSurveyOpen,
  setSurveyClaimed,
  calendarOpen,
  setCalendarOpen,
  radarState,
  setRadarState,
  onRadarAsk,
  renewOpen,
  guestDeviceId,
  renewExpired,
  resolveInlineRenew,
  renameDlg,
  setRenameDlg,
  submitRenameDialog,
  quota,
  setQuota,
  requestInlineRenew,
}) {
  return (
    <>
      <LazyModalBoundary key={`settings-${panelOpen}`} onError={() => setPanelOpen(false)}>
        <Suspense fallback={null}>
          {panelOpen && (
            <ChatSettingsDrawer
              open={panelOpen}
              onClose={() => setPanelOpen(false)}
              isMobile={isMobile}
              sec={sec}
              setSec={setSec}
              mDetail={mDetail}
              setMDetail={setMDetail}
              dark={dark}
              setDark={setDark}
              density={density}
              setDensity={setDensity}
              autoCite={autoCite}
              setAutoCite={setAutoCite}
              effort={effort}
              updateEffort={updateEffort}
              mem={mem}
              memText={memText}
              setMemText={setMemText}
              memBusy={memBusy}
              addMemory={addMemory}
              delMemory={delMemory}
              clearMemory={clearMemory}
              authName={authName}
              tier={tier}
              limitsInfo={limitsInfo}
              setPwdOpen={setPwdOpen}
              setEmailOpen={setEmailOpen}
              doLogout={doLogout}
              onOpenAuth={onOpenAuth}
              resetUiPrefs={resetUiPrefs}
              feedbackUrl={feedbackUrl}
              onClearGuestLocal={!authName ? clearGuestLocal : undefined}
            />
          )}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`fb-${feedbackOpen}`} onError={() => setFeedbackOpen(false)}>
        <Suspense fallback={null}>
          {feedbackOpen && <FeedbackModal open={feedbackOpen} onClose={() => setFeedbackOpen(false)} />}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`acct-${pwdOpen}-${emailOpen}`} onError={() => { setPwdOpen(false); setEmailOpen(false) }}>
        <Suspense fallback={null}>
          {pwdOpen && <PasswordModal open={pwdOpen} onClose={() => setPwdOpen(false)} />}
          {emailOpen && <EmailBindModal open={emailOpen} onClose={() => setEmailOpen(false)} />}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`survey-${surveyOpen}`} onError={() => setSurveyOpen(false)}>
        <Suspense fallback={null}>
          {surveyOpen && (
            <SurveyModal
              open={surveyOpen}
              onClose={() => setSurveyOpen(false)}
              authName={authName}
              onOpenAuth={onOpenAuth}
              onStatusChange={(st) => setSurveyClaimed(Boolean(st?.reward_granted))}
            />
          )}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`cal-${calendarOpen}`} onError={() => setCalendarOpen(false)}>
        <Suspense fallback={null}>
          {calendarOpen && (
            <Modal
              open={calendarOpen}
              title={null}
              footer={null}
              centered
              onCancel={() => setCalendarOpen(false)}
              width="min(680px, 94vw)"
              className="ky-cal-modal"
              styles={{ body: { padding: '20px 22px 18px', maxHeight: '84vh', overflowY: 'auto' } }}
            >
              <ExamCalendarBoard />
            </Modal>
          )}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`radar-${radarState.open}`} onError={() => setRadarState((prev) => ({ ...prev, open: false }))}>
        <Suspense fallback={null}>
          {radarState.open && (
            <BoomBustRadar
              open={radarState.open}
              initialMode={radarState.mode}
              initialExam408={radarState.exam408}
              initialMajorPrefix={radarState.majorPrefix}
              initialTier={radarState.tier}
              onClose={() => setRadarState((prev) => ({ ...prev, open: false }))}
              onAsk={onRadarAsk}
            />
          )}
        </Suspense>
      </LazyModalBoundary>

      <LazyModalBoundary key={`renew-${renewOpen}`} onError={() => resolveInlineRenew(false)}>
        <Suspense fallback={null}>
          {renewOpen && (
            <GuestRenewModal
              open={renewOpen}
              deviceId={guestDeviceId}
              expired={renewExpired}
              onSuccess={() => resolveInlineRenew(true)}
              onCancel={() => resolveInlineRenew(false)}
              onOpenAuth={onOpenAuth}
            />
          )}
        </Suspense>
      </LazyModalBoundary>

      <Modal
        open={renameDlg.open}
        title="重命名会话"
        okText="保存"
        cancelText="取消"
        onOk={submitRenameDialog}
        onCancel={() => setRenameDlg({ open: false, tid: '', value: '' })}
      >
        <Input
          autoFocus
          maxLength={80}
          placeholder="请输入新的会话标题"
          value={renameDlg.value}
          onChange={(e) => setRenameDlg((prev) => ({ ...prev, value: e.target.value }))}
          onPressEnter={submitRenameDialog}
        />
      </Modal>

      <Modal
        open={quota.open}
        title={quota.expired ? '游客会话已过期' : (quota.reverify ? '需要重新人机验证' : '今日免费额度已用完')}
        onCancel={() => setQuota({ open: false, message: '', reverify: false, expired: false })}
        footer={[
          <Button key="later" onClick={() => setQuota({ open: false, message: '', reverify: false, expired: false })}>稍后再试</Button>,
          quota.reverify ? (
            <Button key="reverify" type="primary" onClick={() => {
              const isExp = !!quota.expired
              setQuota({ open: false, message: '', reverify: false, expired: false })
              requestInlineRenew(isExp)
            }}>原地人机验证</Button>
          ) : (
            <Button key="login" type="primary" onClick={() => {
              setQuota({ open: false, message: '', reverify: false, expired: false })
              onOpenAuth?.()
            }}>登录 / 注册继续</Button>
          ),
        ]}
      >
        <p>{quota.expired
          ? '游客会话已过期，请重新完成人机验证后继续。'
          : (quota.reverify
            ? '当前网络今日游客提问较多，请重新完成人机验证后继续。'
            : (quota.message || '注册并登录后可获得每日额度，并保存问答历史。'))}</p>
      </Modal>
    </>
  )
}
