import {useEffect, useState} from 'react'
import {Link, useSearchParams} from 'react-router-dom'
import {ReadingChart} from './ReadingChart'
import {percent} from './readingFormat'
import './reading.css'
import './stBrief.css'

const stages = {
  held: '回踩守住',
  breakout: '已突破，等回踩',
  failed: '突破后跌回',
  building: '低点抬高，等过前高',
  bouncing: '短线反弹',
  weak: '仍偏弱',
  observed: '当日观察',
  suspended: '停牌',
  insufficient: '资料待补',
} as const

const categories = {
  disclosure: '公告',
  risk: '风险警示',
  investigation: '立案与处罚',
  suspension: '停复牌与控制权',
} as const

type Scope = 'all' | 'watch' | 'screen' | 'breakout'
type Stage = keyof typeof stages
type Category = keyof typeof categories
type Mode = 'replay' | 'reference' | 'unavailable'
type Point = {date: string; price: number}
type Stock = {
  symbol: string
  name: string
  stage: Stage
  next: string
  watch: boolean
  label?: string
  observation?: string
  source_url?: string
  source_label?: string
  change?: number | null
  close?: number | null
  ma5?: number | null
  ma20?: number | null
  range_position?: number | null
  vol5?: number | null
  vol20?: number | null
  checks?: {low_zone: boolean | null; above_ma5: boolean; volume: boolean | null}
  levels?: {
    floor?: Point; higher_low?: Point; resistance?: Point; breakout?: Point
    retest?: Point; failed?: Point; first_breakout?: Point; previous_failed?: Point; intraday_rejection?: boolean; breakout_volume_multiple?: number | null
  }
  bars?: {date: string; close: number; low: number; high: number}[]
}
type Event = {
  id: string; symbol: string; name: string; category: Category
  title: string; timing: string; fact: string; next: string; source_url: string
}
type Market = {
  headline: string; next: string; st_name: string; st_change: number | null
  benchmark_name: string; benchmark_change: number | null; excess: number | null
  up: number; flat: number; down: number; member_count: number
  ma20_above: number; ma20_total: number; amount_billion: number | null; amount_ratio20?: number
  halted: number; median_change: number | null; flow?: {date: string; value: number}[]
}
type Brief = {
  version: 'st_brief_v1'
  date: string
  today: string
  mode: Mode
  dates: {date: string; mode: Mode}[]
  latest_replay: string | null
  market: Market | null
  stocks: Stock[]
  events: Event[]
  coverage: {prices: string; events: string; source?: string; source_url?: string}
}

const fmt = (value?: number | null, digits = 2) => value == null ? '—' : value.toFixed(digits)
const signed = (value?: number | null) => value == null ? '—' : `${value > 0 ? '+' : ''}${fmt(value)}`
const price = (value?: number | null) => value == null ? '—' : `${fmt(value)} 元`
const pos = (value?: number | null) => value == null ? '—' : `${fmt(value * 100, 1)}%`
const tone = (value?: number | null) => value == null || value === 0 ? undefined : value > 0 ? 'up' : 'down'
const volume = (n?: number | null) => n == null ? '—' : `${fmt(n)}×`
const label = (stock: Stock) => stock.label ?? stages[stock.stage]
const passes = (stock: Stock) => Boolean(stock.checks?.above_ma5 && stock.checks.low_zone && stock.checks.volume)

function Source({url, children}: {url: string; children: string}) {
  return <a href={url} target="_blank" rel="noreferrer">{children} ↗</a>
}

function MarketBrief({market}: {market: Market}) {
  const counted = market.up + market.flat + market.down
  return <section className="st-brief-market" aria-labelledby="st-brief-headline">
    <h2 id="st-brief-headline">{market.headline}</h2>
    <dl className="st-brief-metrics">
      <div><dt>{market.st_name}</dt><dd data-tone={tone(market.st_change)}>{percent(market.st_change)}</dd><small>当日涨跌</small></div>
      <div><dt>相对{market.benchmark_name}</dt><dd data-tone={tone(market.excess)}>{signed(market.excess)}</dd><small>百分点 · 基准 {percent(market.benchmark_change)}</small></div>
      <div><dt>站上 20 日线</dt><dd>{market.ma20_total > 0 ? pos(market.ma20_above / market.ma20_total) : '—'}</dd><small>{market.ma20_above} / {market.ma20_total} 只可计算</small></div>
      <div><dt>成交额</dt><dd>{fmt(market.amount_billion)}</dd><small>亿元{market.amount_ratio20 != null && ` · 20 日均值的 ${volume(market.amount_ratio20)}`}</small></div>
    </dl>
    <div className="st-brief-market-notes">
      <div>
        <p>上涨 <b>{market.up}</b> · 平盘 <b>{market.flat}</b> · 下跌 <b>{market.down}</b></p>
        {counted > 0 && <div className="st-brief-breadth" role="img" aria-label={`上涨 ${market.up}，平盘 ${market.flat}，下跌 ${market.down}`}>
          <span style={{flexGrow: market.up}}/><span style={{flexGrow: market.flat}}/><span style={{flexGrow: market.down}}/>
        </div>}
        <small>有涨跌数据 {counted} / {market.member_count} · 停牌 {market.halted} · 典型个股 {percent(market.median_change)}（中位数）</small>
      </div>
      <div><p><b>下一次怎么判断</b></p><p>{market.next}</p></div>
    </div>
    {market.flow && <details className="st-brief-details">
      <summary>订单结构 · 大单净额为负，绝对额收窄</summary>
      <p>{market.flow.map(row => `${row.date} ${signed(row.value)} 亿元`).join(' → ')}。这是供应商按订单分档的估算。</p>
      <Source url="https://emdesk.eastmoney.com/pc_activity/Pages/VIPTrade/pages/link/l2.html">东方财富口径</Source>
    </details>}
  </section>
}

function StockDetail({stock}: {stock: Stock}) {
  const marks = stock.levels
  const points = stock.bars ?? []
  const close0 = points[0]?.close
  const checkpoints: [string, Point | undefined][] = [
    ['近期低点', marks?.floor], ['较高低点', marks?.higher_low], ['前一轮反弹高点', marks?.resistance],
    ['首次收过前高', marks?.first_breakout ?? marks?.breakout], ['前次跌回', marks?.previous_failed],
    ['重新收过前高', marks?.first_breakout ? marks?.breakout : undefined], ['回踩守住', marks?.retest], ['收盘跌回', marks?.failed],
  ]
  return <div className="st-brief-stock-detail">
    {stock.observation && <p>{stock.observation}</p>}
    {stock.checks && <dl className="st-brief-stock-numbers">
      <div><dt>收盘</dt><dd>{price(stock.close)}</dd></div>
      <div><dt>5 日 / 20 日均价</dt><dd>{fmt(stock.ma5)} / {fmt(stock.ma20)} 元</dd></div>
      <div><dt>60 日区间位置</dt><dd>{pos(stock.range_position)}</dd></div>
      <div><dt>前 5 日 / 非全天同价量比</dt><dd>{volume(stock.vol5)} / {volume(stock.vol20)}</dd></div>
    </dl>}
    {marks && <ol className="st-brief-checkpoints">{checkpoints.flatMap(([description, mark]) => mark ? [
      <li key={description}><span>{description}</span><b>{price(mark.price)}</b><time>{mark.date}</time></li>,
    ] : [])}</ol>}
    {marks?.intraday_rejection && <p>盘中曾越过前高，收盘还未越过。</p>}
    {marks?.breakout && <p>本次突破相对前 5 根日线的量比为 {volume(marks.breakout_volume_multiple)}。</p>}
    <p><b>接下来看</b> {stock.next}</p>
    {stock.source_url && <Source url={stock.source_url}>{stock.source_label ?? '原始行情'}</Source>}
    {points.length > 1 && <details className="st-brief-details">
      <summary>展开最近 20 根收盘走势</summary>
      <ReadingChart label={`${stock.name}最近 20 根前复权日线`} series={[{
        key: stock.symbol, name: stock.name,
        change_pct: (points.at(-1)!.close / close0 - 1) * 100,
        points: points.map(p => ({date: p.date, value: p.close, level: p.close / close0 * 100})),
      }]}/>
    </details>}
  </div>
}

function StockBrief({stocks, mode, date}: {stocks: Stock[]; mode: Mode; date: string}) {
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<Scope>(mode === 'replay' && stocks.some(stock => stock.watch) ? 'watch' : 'all')
  const [limit, setLimit] = useState(12)
  const [expanded, setExpanded] = useState<string | null>(() => (
    stocks.find(stock => stock.symbol === '603398') ?? stocks.find(stock => stock.watch)
  )?.symbol ?? null)
  const value = search.trim().toLowerCase()
  const watch = stocks.filter(s => s.watch)
  const checked = stocks.filter(s => s.checks)
  const above = checked.filter(s => s.checks?.above_ma5)
  const low = above.filter(s => s.checks?.low_zone)
  const screen = low.filter(passes)
  const options: {id: Scope; text: string; count: number}[] = [
    {id: 'all', text: mode === 'replay' ? '全部成分' : '当日案例', count: stocks.length},
    {id: 'watch', text: '我的跟踪', count: watch.length},
  ]
  if (mode === 'replay') options.push(
    {id: 'screen', text: '低位放量筛选', count: screen.length},
    {id: 'breakout', text: '已突破或守住', count: stocks.filter(s => s.stage === 'held' || s.stage === 'breakout').length},
  )
  const shown = stocks.filter((s) => {
    if (value) return s.symbol.includes(value) || s.name.toLowerCase().includes(value)
    if (filter === 'watch') return s.watch
    if (filter === 'screen') return passes(s)
    if (filter === 'breakout') return s.stage === 'held' || s.stage === 'breakout'
    return true
  }).sort((a, b) => Number(b.watch) - Number(a.watch) || a.symbol.localeCompare(b.symbol))
  return <section className="st-brief-section" aria-labelledby="st-brief-stocks">
    <div className="st-brief-section-head">
      <div><h2 id="st-brief-stocks">个股走到哪一步</h2><p>先看位置，再看低点有没有抬高、前高能否越过、回落能否守住。</p></div>
      <label className="st-brief-search">查个股<input type="search" value={search} onChange={e => {setSearch(e.target.value); setLimit(12)}} placeholder="简称或代码"/></label>
    </div>
    {mode === 'replay' && <p className="st-brief-funnel">
      可算均线 {checked.length} → 站上 5 日线 {above.length} → 仍处 60 日区间下四分之一 {low.length} → 前 5 日量比超过 1.3 {screen.length}
      {checked.some(s => s.checks?.low_zone == null || s.checks.volume == null) && '。缺项留待补齐。'}
    </p>}
    <div className="st-brief-filters" aria-label="个股范围">
      {options.map(option => <button key={option.id} type="button" aria-pressed={!value && filter === option.id}
        onClick={() => {setSearch(''); setFilter(option.id); setLimit(12)}}>{option.text} <span>{option.count}</span></button>)}
    </div>
    {value && <p className="st-brief-muted" role="status">全部样本中找到 {shown.length} 只</p>}
    {!shown.length ? <p className="st-brief-muted">这个范围内没有可展示的个股。</p> :
      <div className="st-brief-stock-list">
        {shown.slice(0, limit).map(stock => <div className="st-brief-stock" key={stock.symbol}>
          <button type="button" className="st-brief-stock-row" aria-expanded={expanded === stock.symbol}
            onClick={() => setExpanded(expanded === stock.symbol ? null : stock.symbol)}>
            <span><b>{stock.name}</b><small>{stock.symbol}</small></span>
            <span className="st-brief-stage" data-stage={stock.stage}>{label(stock)}</span>
            <span className="st-brief-stock-price">{price(stock.close)} <small data-tone={tone(stock.change)}>{percent(stock.change ?? null)}</small></span>
            <span aria-hidden="true">{expanded === stock.symbol ? '−' : '+'}</span>
          </button>
          {expanded === stock.symbol && <StockDetail key={`${date}-${stock.symbol}`} stock={stock}/>}
        </div>)}
        {shown.length > limit && <button className="st-brief-more" type="button" onClick={() => setLimit(n => n + 24)}>
          显示更多个股 · 当前 {limit}/{shown.length}
        </button>}
      </div>}
  </section>
}

function EventBrief({events, note, date, mode}: {events: Event[]; note: string; date: string; mode: Mode}) {
  const [filter, setFilter] = useState<Category | 'all'>('all')
  const shown = filter === 'all' ? events : events.filter(event => event.category === filter)
  return <section className="st-brief-section" aria-labelledby="st-brief-events">
    <div className="st-brief-section-head">
      <div><h2 id="st-brief-events">{mode === 'replay' ? '当日公告线索' : '当日有哪些实质变化'}</h2><p>{note}</p></div>
      {mode === 'replay' && <Link to={`/daily?day=${date}`}>查看当日公告与研究队列 →</Link>}
    </div>
    {events.length > 0 && <>
      <div className="st-brief-filters" aria-label="事件类型">
        <button type="button" aria-pressed={filter === 'all'} onClick={() => setFilter('all')}>全部 <span>{events.length}</span></button>
        {(Object.keys(categories) as Category[]).map(category => <button key={category} type="button"
          aria-pressed={filter === category} onClick={() => setFilter(category)}>{categories[category]} <span>{events.filter(e => e.category === category).length}</span></button>)}
      </div>
      {shown.length ? <ul className="st-brief-events">{shown.map(event => <li key={event.id}>
        <div><b>{event.name}</b><small>{event.symbol} · {categories[event.category]}</small></div>
        <div><h3>{event.title}</h3><small>{event.timing}</small><p>{event.fact}</p><Source url={event.source_url}>查看公告</Source></div>
        <p><b>下一条证据</b><br/>{event.next}</p>
      </li>)}</ul> : <p className="st-brief-muted">这份简报没有核对过该类型的公告。</p>}
    </>}
  </section>
}

export function STBrief() {
  const [search, setSearch] = useSearchParams()
  const day = search.get('day') ?? ''
  const [revision, setRevision] = useState(0)
  const requestKey = `${day}:${revision}`
  const [result, setResult] = useState<{key: string; data?: Brief; error?: string}>()
  const view = result?.key === requestKey ? result : undefined
  const brief = view?.data

  useEffect(() => {
    const controller = new AbortController()
    const query = day ? `?${new URLSearchParams({day})}` : ''
    async function load() {
      try {
        const response = await fetch(`/api/v1/workbench/st-brief${query}`, {signal: controller.signal, cache: 'no-store'})
        if (!response.ok) throw new Error(response.status === 422 ? '交易日格式无效。' : '简报暂时无法读取。')
        const data: Brief = await response.json()
        if (data.version !== 'st_brief_v1' || !Array.isArray(data.stocks) || !Array.isArray(data.dates)) {
          throw new Error('简报数据格式无效。')
        }
        if (!controller.signal.aborted) setResult({key: requestKey, data})
      } catch (error) {
        if (!controller.signal.aborted) setResult({key: requestKey, error: error instanceof Error ? error.message : '简报暂时无法读取。'})
      }
    }
    void load()
    return () => controller.abort()
  }, [day, requestKey])

  const select = (next: string) => setSearch(next ? {day: next} : {})
  return <article className="st-brief reading-page">
    <header className="st-brief-toolbar">
      <h1>ST 收盘简报</h1>
      <div className="st-brief-controls">
        <label>交易日<select value={day} onChange={e => select(e.target.value)}>
          <option value="">最新可读{brief && !day ? ` · ${brief.date}` : ''}</option>
          {day && !brief?.dates.some(item => item.date === day) && <option value={day}>{day}</option>}
          {brief && brief.today !== day && !brief.dates.some(item => item.date === brief.today) &&
            <option value={brief.today}>{brief.today} · 待补</option>}
          {brief?.dates.map(item => <option key={item.date} value={item.date}>
            {item.date} · {item.mode === 'reference' ? '外部复盘' : '本地复算'}
          </option>)}
        </select></label>
        <button type="button" onClick={() => setRevision(v => v + 1)} disabled={!view}>重读已存数据</button>
      </div>
    </header>
    {!view && <p role="status" className="st-brief-notice">正在读取收盘数据…</p>}
    {view?.error && <p role="alert" className="st-brief-notice">{view.error} <Link to="/market">打开市场回顾 →</Link></p>}
    {brief && <>
      <div className="st-brief-notice">
        <b>{brief.mode === 'reference' ? '外部复盘' : brief.mode === 'replay' ? '本地复算' : '无可用快照'} · <time>{brief.date}</time></b>
        <span>{brief.coverage.prices}</span>
        {brief.mode !== 'replay' && brief.latest_replay && <button type="button" onClick={() => select(brief.latest_replay!)}>
          用本地数据复算 · {brief.latest_replay} →
        </button>}
        {brief.mode === 'unavailable' && <button type="button" onClick={() => select('')}>查看最新可读交易日 →</button>}
      </div>
      {brief.market && <MarketBrief market={brief.market}/>}
      {brief.stocks.length > 0 && <StockBrief key={brief.date} date={brief.date} stocks={brief.stocks} mode={brief.mode}/>}
      <EventBrief key={brief.date} events={brief.events} note={brief.coverage.events} date={brief.date} mode={brief.mode}/>
      <details className="st-brief-details">
        <summary>判断口径与来源</summary>
        <p>60 日区间位置用当日收盘在最近 60 个市场交易日高低区间的位置。前 5 根有效日线量比排除当日，另列以前 20 根非全天同价日线作基线的量比。</p>
        <p>价格结构以最近 15 根日线的低点为起点。较高低点须经右侧日线确认。突破须收过前一轮反弹高点。回踩要求之后的低点进入该价位上下 2% 且收盘守住，随后收盘跌回记为失败，重新收过前高时再等下一次回踩。</p>
        <p>逐股阶段描述历史价格结构，筛选阈值暂未经过独立回测。外部复盘的基准与本地复算分别列示。</p>
        {brief.coverage.source && <p>{brief.coverage.source}</p>}
        {brief.coverage.source_url && <Source url={brief.coverage.source_url}>查看外部复盘原文</Source>}
      </details>
      <nav className="st-brief-links" aria-label="研究详情">
        <Link to="/market">市场回顾与长期对照 →</Link><Link to="/learning">公告原文与跟踪历史 →</Link>
      </nav>
    </>}
  </article>
}
