import { Input, Button, Tag, Segmented, Drawer, Modal, Switch } from 'antd'
import { Settings, SlidersHorizontal, ArrowLeft, X, User, HelpCircle, Shield, Crown, RotateCcw } from 'lucide-react'
import { MEM_CAP, MEM_KIND, SET_SECTIONS, TIER_LABEL, TIER_COLOR, _initials } from '../lib/constants'
import EffortSlider from './EffortSlider'

export default function ChatSettingsDrawer({
  open, onClose, isMobile, sec, setSec, mDetail, setMDetail,
  dark, setDark, density, setDensity, autoCite, setAutoCite,
  effort, updateEffort, mem, memText, setMemText, memBusy,
  addMemory, delMemory, clearMemory, authName, tier, limitsInfo,
  setPwdOpen, setEmailOpen, doLogout, onOpenAuth, resetUiPrefs, feedbackUrl,
  onClearGuestLocal,
}) {
  const setPanelOpen = (v) => { if (!v) onClose?.() }

  const secBody = (key) => {
    if (key === 'general') {
      return (
        <>
          <div className="ky-set-card">
            <div className="ky-set-h">外观与阅读</div>
            <div className="ky-set-row">
              <span>界面主题</span>
              <Segmented size="small" value={dark ? 'dark' : 'light'} options={[
                { label: '浅色', value: 'light' }, { label: '暗色', value: 'dark' }]}
                onChange={(v) => setDark && setDark(v === 'dark')} />
            </div>
            <div className="ky-set-row">
              <span>阅读密度</span>
              <Segmented size="small" value={density} options={[
                { label: '紧凑', value: 'compact' },
                { label: '标准', value: 'default' },
                { label: '宽松', value: 'comfortable' }]}
                onChange={setDensity} />
            </div>
            <div className="ky-set-row">
              <span>默认展开引用来源</span>
              <Switch size="small" checked={autoCite}
                      onChange={(v) => { setAutoCite(v); localStorage.setItem('ky_auto_cite', v ? '1' : '0') }} />
            </div>
          </div>
          <div className="ky-set-card">
            <div className="ky-set-h">快捷键</div>
            <div className="ky-set-shortcuts">
              <div className="ky-kbd-row"><span>搜索历史会话</span><kbd>Ctrl+K</kbd></div>
              <div className="ky-kbd-row"><span>新建对话</span><kbd>Ctrl+Shift+O</kbd></div>
              <div className="ky-kbd-row"><span>关闭设置或来源面板</span><kbd>Esc</kbd></div>
            </div>
          </div>
        </>
      )
    }
    if (key === 'personal') {
      return (
        <>
          <div className="ky-set-card">
            <EffortSlider value={effort} onChange={updateEffort} />
          </div>
          <div className="ky-set-card">
            <div className="ky-set-h">个人记忆 <span className="ky-set-count">{mem.filter(it => it.kind === 'note').length}/{MEM_CAP}</span></div>
            <div className="ky-mem-list">
              {!mem.length && (
                <div className="ky-set-note" style={{ marginTop: 0 }}>
                  还没有笔记。系统会在后台使用最近会话焦点；这里只显示你主动添加的笔记和最近会话摘要。
                </div>
              )}
              {mem.map(it => (
                <div key={it.id} className="ky-mem-item" title={it.src_thread ? `来源会话 ${it.src_thread}` : undefined}>
                  <span className="ky-mem-kind">{MEM_KIND[it.kind] || '笔记'}</span>
                  <span className="ky-mem-text">{it.text}</span>
                  {it.src_thread && <span className="ky-mem-kind">{String(it.src_thread).slice(0, 8)}</span>}
                  {it.deletable !== false && (
                    <button type="button" className="ky-mem-del" title="删除这条记忆"
                            onClick={() => delMemory(it.id)}>
                      <X size={13} className="ky-ic" />
                    </button>
                  )}
                </div>
              ))}
            </div>
            <div className="ky-set-form">
              <Input size="small" placeholder="添加一条备考目标或偏好（≤200 字）" maxLength={200}
                     value={memText} onChange={(e) => setMemText(e.target.value)}
                     onPressEnter={addMemory} />
            </div>
            <div className="ky-set-btns">
              <Button size="small" type="primary" loading={memBusy}
                      disabled={!memText.trim()} onClick={addMemory}>添加</Button>
              {mem.length > 0 &&
                <Button size="small" danger onClick={clearMemory}>清空我的记忆</Button>}
            </div>
            <div className="ky-set-note">
              记忆只属于当前身份（{authName ? '账号 ' + authName : '本机匿名设备'}），他人不可见；
              笔记最多保留最近 {MEM_CAP} 条，超出自动淘汰最旧。
            </div>
          </div>
        </>
      )
    }
    if (key === 'profile') {
      const asks = limitsInfo?.usage?.asks ?? 0
      const capDay = limitsInfo?.limits?.ask_per_day ?? 0
      const capMin = limitsInfo?.limits?.ask_per_min ?? 0
      const pct = capDay > 0 ? Math.min(100, Math.round((asks / capDay) * 100)) : 0
      return (
        <>
          <div className="ky-set-card">
            <div className="ky-profile-hero">
              <span className="ky-user-avatar is-lg">{_initials(authName || '游客')}</span>
              <div className="ky-profile-meta">
                <div className="ky-profile-name">
                  <b>{authName || '游客模式'}</b>
                  <Tag color={authName ? (TIER_COLOR[tier] || 'blue') : 'default'}>
                    {authName ? (tier === 'user' ? '免费版' : (TIER_LABEL[tier] || '普通用户')) : '未登录'}
                  </Tag>
                </div>
                <div className="ky-set-note" style={{ marginTop: 2 }}>
                  {authName
                    ? '会话按账号隔离存储，支持跨设备同步查看。'
                    : '当前为本机游客会话，登录后可将历史会话与记忆关联到账号。'}
                </div>
              </div>
            </div>
            <div className="ky-set-btns">
              {authName ? (
                <>
                  <Button size="small" onClick={() => setPwdOpen(true)}>修改密码</Button>
                  <Button size="small" onClick={() => setEmailOpen(true)}>绑定邮箱</Button>
                  <Button size="small" onClick={doLogout}>退出登录</Button>
                </>
              ) : (
                <Button size="small" type="primary"
                        onClick={() => { setPanelOpen(false); onOpenAuth?.() }}>
                  登录 / 注册
                </Button>
              )}
            </div>
          </div>
          {limitsInfo && (
            <div className="ky-set-card">
              <div className="ky-set-h">今日使用额度</div>
              <div className="ky-quota-head">
                <span>今日提问：{asks}{capDay > 0 ? ` / ${capDay} 次` : '（不限）'}</span>
                <span>每分钟上限：{capMin > 0 ? `${capMin} 次` : '不限'}</span>
              </div>
              {capDay > 0 && (
                <div className="ky-quota-bar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
                  <span style={{ width: `${pct}%` }} />
                </div>
              )}
            </div>
          )}
        </>
      )
    }
    if (key === 'plan') {
      const planLabel = !authName ? '未登录（游客）' : (tier === 'vip' ? 'VIP 会员' : tier === 'admin' ? '管理员' : '免费版')
      return (
        <>
          <div className="ky-set-card">
            <div className="ky-set-h">当前订阅等级</div>
            <div className="ky-plan-current">
              <div>
                <div className="ky-plan-name">{planLabel}</div>
                <div className="ky-set-note" style={{ marginTop: 2 }}>
                  {tier === 'vip' || tier === 'admin'
                    ? '已解锁高配额与全量深度分析通道。'
                    : '包含数据直查、溯源核对、院校对比与常规思考强度。'}
                </div>
              </div>
              <Tag color={TIER_COLOR[tier] || 'blue'}>{planLabel}</Tag>
            </div>
          </div>
          <div className="ky-plan-grid">
            <div className={`ky-plan-tile ${tier === 'user' || !authName ? 'is-current' : ''}`}>
              <div className="ky-plan-tile-h">免费版 / 游客</div>
              <ul>
                <li>全库分数线、计划数与改考对比直查</li>
                <li>自动联网补证与双源置信徽标</li>
                <li>思考强度 low / med / high 自由切换</li>
              </ul>
            </div>
            <div className={`ky-plan-tile ${tier === 'vip' ? 'is-current' : ''}`}>
              <div className="ky-plan-tile-h">VIP 会员</div>
              <ul>
                <li>更高每日提问与每分钟并发配额</li>
                <li>优先响应高强度多维择校推理</li>
                <li>跨设备长期记忆与专属订阅推送</li>
              </ul>
            </div>
          </div>
          <div className="ky-set-note" style={{ marginTop: 10 }}>
            如需升级订阅或申请邀请码，可前往「帮助与反馈」通过联系入口说明需求。
          </div>
        </>
      )
    }
    if (key === 'data') {
      return (
        <>
          <div className="ky-set-card">
            <div className="ky-set-h">会话与隐私边界</div>
            <div className="ky-set-note" style={{ marginTop: 0 }}>
              会话与个人记忆严格按当前身份（owner）隔离存储；在侧栏可逐条重命名或删除，删除只影响你自己的记录。
              本面板不提供任何跨用户、重建索引或运维管理入口。
            </div>
          </div>
          <div className="ky-set-card">
            <div className="ky-set-h">本机界面偏好</div>
            <div className="ky-set-note" style={{ marginTop: 0, marginBottom: 10 }}>
              重置思考强度、阅读密度与引用默认展开状态为默认值（不影响云端会话与个人记忆）。
            </div>
            <Button size="small" icon={<RotateCcw size={13} className="ky-ic" />} onClick={resetUiPrefs}>
              恢复默认界面偏好
            </Button>
          </div>
          {onClearGuestLocal && (
            <div className="ky-set-card">
              <div className="ky-set-h">公用设备 / 本机游客记录清理</div>
              <div className="ky-set-note" style={{ marginTop: 0, marginBottom: 10 }}>
                彻底清空当前浏览器的游客 IndexedDB 缓存、注销当前游客 Cookie 并更换随机设备标识（防公用电脑下一位访客读取或误迁）。
              </div>
              <Button size="small" danger onClick={() => { onClearGuestLocal(); onClose?.() }}>
                清除本机游客记录
              </Button>
            </div>
          )}
        </>
      )
    }
    return (
      <>
        <div className="ky-set-card">
          <div className="ky-set-h">关于考研助手</div>
          <div className="ky-set-note" style={{ marginTop: 0 }}>
            考研数据问答助手 · 回答中的院校分数线、招生计划与初试科目来自可溯源数据库，
            支持点击引用角标逐条核对原始来源，也支持直接粘贴或上传分数线/简章截图识别问答。
          </div>
        </div>
        <div className="ky-set-card">
          <div className="ky-set-h">数据口径分级图例</div>
          <div className="ky-legend-grid">
            <span><Tag color="green">官方公告</Tag> 研招网/院校研究生院官方发布</span>
            <span><Tag color="blue">双源核验</Tag> 两条以上独立来源交叉印证</span>
            <span><Tag color="orange">单源待核</Tag> 单一渠道采集，建议结合官网复核</span>
            <span><Tag>跨校衍生</Tag> 经公式推算或历史规律外推</span>
          </div>
        </div>
        <div className="ky-set-card">
          <div className="ky-set-h">问题反馈与支持</div>
          <Button size="small" type="primary" ghost href={feedbackUrl} target="_blank" rel="noreferrer">
            前往帮助与联系页面
          </Button>
        </div>
      </>
    )
  }

      {/* R33：设置面板——只含**用户级**设置（外观 / 本人账号 / 生成参数 / 关于）。
          刻意不提供任何管理能力：无「清空全部会话」「重建索引」「切换模型通道」
          「查看服务器配置/日志」「跨用户查看」；删除会话仍只走本人 owner 作用域的
          DELETE /api/threads/{id}（服务端已有越权 404 保护）。 */}
  const curLabel = SET_SECTIONS.find(s => s.key === sec)?.label || '设置'
  const navList = (
    <nav className="ky-set-nav" aria-label="设置分区">
      {!isMobile && <div className="ky-set-brand">考研问答</div>}
      {SET_SECTIONS.map(s => {
        const ic = ({
          general: <Settings size={15} className="ky-ic" />,
          personal: <SlidersHorizontal size={15} className="ky-ic" />,
          profile: <User size={15} className="ky-ic" />,
          plan: <Crown size={15} className="ky-ic" />,
          data: <Shield size={15} className="ky-ic" />,
          help: <HelpCircle size={15} className="ky-ic" />,
        })[s.key]
        return (
          <button key={s.key} type="button"
                  className={`ky-set-navbtn ${sec === s.key ? 'on' : ''}`}
                  onClick={() => { setSec(s.key); if (isMobile) setMDetail(true) }}>
            <span className="ky-set-navic">{ic}</span>
            <span>{s.label}</span>
          </button>
        )
      })}
    </nav>
  )

  const innerWrap = (
    <div className="ky-set-wrap">
      {(!isMobile || !mDetail) && navList}
      <div className="ky-set-body">
        {!isMobile && (
          <div className="ky-set-mhead">
            <h3 className="ky-set-mtitle">{curLabel}</h3>
            <button type="button" className="ky-set-close" aria-label="关闭设置"
                    onClick={() => setPanelOpen(false)}>
              <X size={18} className="ky-ic" />
            </button>
          </div>
        )}
        {isMobile && mDetail && (
          <button type="button" className="ky-set-back" onClick={() => setMDetail(false)}>
            <ArrowLeft size={14} className="ky-ic" style={{ marginRight: 4 }} />返回设置
          </button>
        )}
        <div className="ky-set-scroll">
          {(!isMobile || mDetail) && secBody(sec)}
        </div>
      </div>
    </div>
  )

  if (!isMobile) {
    return (
      <Modal
        open={open}
        onCancel={() => setPanelOpen(false)}
        footer={null}
        closable={false}
        keyboard
        centered
        width={760}
        zIndex={1000}
        className="ky-setpanel ky-setmodal"
        wrapClassName="ky-setmodal-wrap"
        styles={{
          mask: {
            backgroundColor: 'rgba(15, 23, 42, 0.42)',
            backdropFilter: 'blur(12px)',
            WebkitBackdropFilter: 'blur(12px)',
          },
          content: {
            padding: 0,
            overflow: 'hidden',
          },
        }}
      >
        {innerWrap}
      </Modal>
    )
  }

  return (
    <Drawer open={open} onClose={() => setPanelOpen(false)} title="设置"
            className="ky-setpanel" placement="bottom"
            styles={{ body: { maxHeight: '78dvh', overflowY: 'auto' },
                      wrapper: { borderTopLeftRadius: 16, borderTopRightRadius: 16 } }}>
      {innerWrap}
    </Drawer>
  )
}
