import { useEffect, useState, useRef } from 'react'
import { useNavigate } from 'react-router-dom'
import { Api, ApiError, storePlayerToken } from '../api'
import { useAppSession } from '../app/context'
import { CASTES, type CasteId } from '../app/constants'

export default function OnboardingPage() {
  const nav = useNavigate()
  const { playerId: globalPlayerId, setCasteId: setGlobalCasteId } = useAppSession()

  const [err, setErr] = useState<string>('')
  const [isRolling, setIsRolling] = useState(false)
  const [isSyncing, setIsSyncing] = useState(false)
  const [syncProgress, setSyncProgress] = useState(0)
  const [resultCaste, setResultCaste] = useState<(typeof CASTES)[number] | null>(null)
  const [rollIndex, setRollIndex] = useState(0)
  const startedRef = useRef(false)

  // 如果没有传递 ID 过来的话，直接回退到菜单
  useEffect(() => {
    if (!globalPlayerId) {
      nav('/menu', { replace: true })
    }
  }, [globalPlayerId, nav])

  // 服务端权威判断：调用 /rooms/join 确定是否需要入局抽签
  useEffect(() => {
    if (!globalPlayerId || startedRef.current) return
    startedRef.current = true

    let canceled = false
    const checkJoinStatus = async () => {
      try {
        const res = await Api.roomJoin({ player_id: globalPlayerId })
        if (canceled) return

        if (res.status === 'already_onboarded' && res.caste_id) {
          const found = CASTES.find(c => c.id === res.caste_id)
          if (found) {
            setGlobalCasteId(found.id as CasteId)
          }
          try {
            const auth = await Api.authClaim({ actor_id: globalPlayerId })
            storePlayerToken(globalPlayerId, auth.token)
          } catch (authErr) {
            console.error('Player identity claim failed', authErr)
          }
          nav('/dashboard', { replace: true })
          return
        }

        // needs_onboarding → 开始抽签
        runLottery()
      } catch (e) {
        if (canceled) return
        if (e instanceof ApiError) setErr(`GATEWAY_ERROR_${e.status}: ${e.message}`)
        else setErr(e instanceof Error ? e.message : String(e))
      }
    }

    void checkJoinStatus()
    return () => { canceled = true; startedRef.current = false }
  }, [globalPlayerId])

  useEffect(() => {
    let timer: number
    if (isRolling) {
      timer = window.setInterval(() => {
        setRollIndex((prev) => (prev + 1) % CASTES.length)
      }, 80)
    }
    return () => clearInterval(timer)
  }, [isRolling])

  useEffect(() => {
    let timer: number
    if (isSyncing) {
      timer = window.setInterval(() => {
        setSyncProgress(prev => {
          if (prev >= 100) {
            clearInterval(timer)
            return 100
          }
          return prev + Math.random() * 15
        })
      }, 200)
    }
    return () => clearInterval(timer)
  }, [isSyncing])

  const runLottery = () => {
    if (!globalPlayerId) return

    setErr('')
    setIsRolling(true)
    setResultCaste(null)

    // 模拟抽取过程
    setTimeout(async () => {
      try {
        setIsRolling(false)
        
        // 随机抽取阶级
        const rand = Math.random()
        let cumulative = 0
        let selected = CASTES[CASTES.length - 1]
        for (const c of CASTES) {
          cumulative += c.weight
          if (rand < cumulative) {
            selected = c
            break
          }
        }
        setResultCaste(selected)
        setIsSyncing(true)
        setSyncProgress(0)
        
        await Api.playersBootstrap({
          player_id: globalPlayerId,
          caste_id: selected.id,
        })
        // Claim this player identity in the current room and keep the signed
        // session token for subsequent authenticated requests.
        try {
          const auth = await Api.authClaim({ actor_id: globalPlayerId })
          storePlayerToken(globalPlayerId, auth.token)
        } catch (authErr) {
          console.error('Player identity claim failed', authErr)
        }
        
        // 并行预加载首屏数据，填入 BootstrapCache 从而加快后续页面展现速度
        const prefetchTasks = [
          // 市场数据
          Api.marketSymbols().catch(e => console.error("Prefetch symbols fail", e)),
          Api.marketSession().catch(e => console.error("Prefetch session fail", e)),
          Api.marketSummary().catch(e => console.error("Prefetch summary fail", e)),
          // 玩家数据
          Api.playerAccount(globalPlayerId).catch(e => console.error("Prefetch account fail", e)),
          Api.accountValuation(`user:${globalPlayerId}`).catch(e => console.error("Prefetch val fail", e)),
          // 默认股票 K 线 (参数与 MarketWidget 一致)
          Api.marketSeries('WST', 200).catch(e => console.error("Prefetch series fail", e)),
          Api.marketCandles('WST', 60, 200).catch(e => console.error("Prefetch candles fail", e)),
          Api.marketQuote('WST').catch(e => console.error("Prefetch quote fail", e)),
          // 新闻数据
          Api.newsInbox(`user:${globalPlayerId}`, 50).catch(e => console.error("Prefetch news inbox fail", e)),
          Api.newsPublicFeed(10).catch(e => console.error("Prefetch news feed fail", e)),
          Api.newsStoreCatalog(`user:${globalPlayerId}`).catch(e => console.error("Prefetch news catalog fail", e)),
          // AI 状态
          Api.hostingStatus(`user:${globalPlayerId}`).catch(e => console.error("Prefetch hosting fail", e)),
        ]
        
        Promise.all(prefetchTasks).finally(() => {
          // 不强制等待数据全加载完，后台静默加载即可
        })
        
        // 等待进度条走完
        setTimeout(() => {
          setGlobalCasteId(selected.id as CasteId)
        }, 1500)
      } catch (e) {
        setIsRolling(false)
        setIsSyncing(false)
        if (e instanceof ApiError) setErr(`GATEWAY_ERROR_${e.status}: ${e.message}`)
        else setErr(e instanceof Error ? e.message : String(e))
      }
    }, 2000)
  }

  function enterGame() {
    nav('/dashboard', { replace: true })
  }

  return (
    <div className="cyber-card" style={{ 
      textAlign: 'center', 
      maxWidth: '500px', 
      margin: '80px auto', 
      padding: '40px',
      background: 'var(--panel-bg)',
      border: '1px solid var(--terminal-border)',
      boxShadow: '0 20px 50px rgba(0,0,0,0.5)',
      position: 'relative',
      overflow: 'hidden'
    }}>
      {/* Background decoration */}
      <div style={{ 
        position: 'absolute', 
        top: 0, left: 0, right: 0, height: '2px', 
        background: isRolling ? 'var(--terminal-info)' : (isSyncing ? 'var(--terminal-success)' : 'var(--terminal-border)'),
        transition: 'background 0.3s'
      }} />

      <h2 style={{ color: '#fff', fontSize: '20px', marginBottom: '8px', letterSpacing: '1px' }}>CITIZEN_REGISTRATION</h2>
      <div style={{ color: '#64748b', fontSize: '11px', marginBottom: '30px', fontFamily: 'monospace' }}>
        CENTRAL_GRID // AUTH_PROTOCOL_v4.2.0
      </div>
      
      {!resultCaste ? (
        <div style={{ marginTop: '20px' }}>
          <div style={{ marginBottom: '24px', fontSize: '13px', color: '#94a3b8', lineHeight: '1.5' }}>
            INITIATING NEURAL LINK FOR <span style={{ color: '#fff', fontWeight: 'bold' }}>{globalPlayerId}</span><br/>
            PLEASE STAND BY
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px', alignItems: 'center' }}>
            
            <div style={{ 
              height: '70px', 
              display: 'flex', 
              flexDirection: 'column',
              alignItems: 'center', 
              justifyContent: 'center',
              fontSize: '18px',
              fontWeight: '700',
              color: isRolling ? 'var(--terminal-info)' : '#1e293b',
              border: '1px solid var(--terminal-border)',
              width: '100%',
              background: 'rgba(15, 23, 42, 0.5)',
              borderRadius: '2px',
              transition: 'all 0.2s',
              fontFamily: 'monospace'
            }}>
              <div style={{ fontSize: '10px', opacity: 0.5, marginBottom: '4px' }}>TARGET_CASTE_POOL</div>
              {isRolling ? CASTES[rollIndex].label.toUpperCase() : '--- STANDBY ---'}
            </div>

          </div>
        </div>
      ) : (
        <div style={{ marginTop: '20px', animation: 'fadeIn 0.5s ease-out' }}>
          <div style={{ fontSize: '12px', color: 'var(--terminal-success)', marginBottom: '8px', fontWeight: 'bold' }}>
            [ ACCESS_GRANTED ]
          </div>
          
          <div style={{ 
            fontSize: '32px', 
            fontWeight: '900', 
            color: resultCaste.color,
            margin: '20px 0 10px 0',
            letterSpacing: '2px',
            textShadow: `0 0 20px ${resultCaste.color}44`
          }}>
            {resultCaste.label.split(' ')[0]}
          </div>
          
          <div style={{ color: '#94a3b8', fontSize: '13px', marginBottom: '30px', minHeight: '40px', lineHeight: '1.6' }}>
            {resultCaste.desc}
          </div>

          {isSyncing && (
            <div style={{ marginBottom: '30px' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '10px', color: '#64748b', marginBottom: '6px', fontFamily: 'monospace' }}>
                <span>ESTABLISHING_SECURE_CHANNEL</span>
                <span>{Math.round(syncProgress)}%</span>
              </div>
              <div style={{ width: '100%', height: '4px', background: '#0f172a', borderRadius: '2px', overflow: 'hidden' }}>
                <div style={{ 
                  width: `${syncProgress}%`, 
                  height: '100%', 
                  background: resultCaste.color,
                  transition: 'width 0.3s ease-out'
                }} />
              </div>
            </div>
          )}
          
          <button 
            onClick={enterGame}
            disabled={isSyncing && syncProgress < 100}
            className="cyber-button"
            style={{
              width: '100%',
              height: '52px',
              fontSize: '14px',
              background: (isSyncing && syncProgress < 100) ? 'transparent' : resultCaste.color,
              borderColor: resultCaste.color,
              color: '#fff',
              fontWeight: '800',
              letterSpacing: '1px',
              opacity: (isSyncing && syncProgress < 100) ? 0.3 : 1,
              boxShadow: (isSyncing && syncProgress < 100) ? 'none' : `0 0 20px ${resultCaste.color}33`
            }}
          >
            {(isSyncing && syncProgress < 100) ? 'SYNCING_WITH_MARKET...' : 'INITIALIZE_TERMINAL'}
          </button>
        </div>
      )}

      {err ? (
        <div style={{ 
          color: 'var(--terminal-error)', 
          marginTop: '24px', 
          fontSize: '11px', 
          padding: '12px', 
          background: 'rgba(239, 68, 68, 0.05)', 
          border: '1px solid rgba(239, 68, 68, 0.2)',
          textAlign: 'left',
          fontFamily: 'monospace'
        }}>
          <span style={{ fontWeight: 'bold' }}>[!] ERROR_DETECTED:</span> {err}
          <div style={{ marginTop: '8px' }}>
            <button 
              onClick={() => nav('/menu')} 
              className="cyber-button" 
              style={{ background: 'transparent', borderColor: 'var(--terminal-error)', color: 'var(--terminal-error)' }}
            >
              RETURN_TO_MAIN_MENU
            </button>
          </div>
        </div>
      ) : null}
      
      <div style={{ marginTop: '40px', fontSize: '9px', color: '#475569', textAlign: 'left', borderTop: '1px solid var(--terminal-border)', paddingTop: '15px', fontFamily: 'monospace', lineHeight: '1.8' }}>
        LINK_STATUS: {isRolling ? 'RANDOMIZING' : (isSyncing ? 'SYNCHRONIZING' : 'STABLE')}<br/>
        ENCRYPTION: AES_256_E2EE<br/>
        LOCATION: SECTOR_7_DISTRICT_B
      </div>
    </div>
  )
}
