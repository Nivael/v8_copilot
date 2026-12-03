import {cleanup, fireEvent, render, screen, within} from '@testing-library/react'
import {MemoryRouter} from 'react-router-dom'
import {afterEach, expect, it, vi} from 'vitest'
import {STBrief} from './STBrief'

const replayDay = '2026-09-03'
const referenceDay = '2026-12-02'
const base = {
  version:'st_brief_v1', today:'2026-12-03', latest_replay:replayDay,
  dates:[{date:referenceDay,mode:'reference'},{date:replayDay,mode:'replay'}],
  market:null, events:[], stocks:[],
  coverage:{prices:'行情覆盖说明',events:'公告覆盖说明'},
}
const replay = {
  ...base, date:replayDay, mode:'replay',
  stocks:[
    {symbol:'603398',name:'ST沐邦',watch:true,stage:'held',close:6.5,next:'继续核对 6.30 元',
      checks:{low_zone:true,above_ma5:true,volume:true},levels:{retest:{date:'2026-09-02',price:6.3}}},
    {symbol:'603378',name:'*ST亚士',watch:false,stage:'bouncing',close:6.1,next:'等回落',
      checks:{low_zone:true,above_ma5:true,volume:false}},
  ],
}
const response = (data: object) => new Response(JSON.stringify(data),{status:200})

afterEach(() => {cleanup(); vi.restoreAllMocks()})

it('opens real replay by date and keeps screen, watch and symbol search distinct', async () => {
  const fetch = vi.spyOn(globalThis,'fetch').mockImplementation(async url => String(url).includes(replayDay)
    ? response(replay)
    : response({...base,date:referenceDay,mode:'reference'}))
  render(<MemoryRouter><STBrief/></MemoryRouter>)
  fireEvent.click(await screen.findByRole('button',{name:`用本地数据复算 · ${replayDay} →`}))
  expect(await screen.findByText('继续核对 6.30 元')).toBeInTheDocument()
  expect(fetch.mock.calls.some(([url]) => String(url).endsWith(`day=${replayDay}`))).toBe(true)
  expect(screen.queryByText('*ST亚士')).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button',{name:/低位放量筛选 1/}))
  expect(screen.getByRole('button',{name:/低位放量筛选 1/})).toHaveAttribute('aria-pressed','true')
  fireEvent.change(screen.getByRole('searchbox',{name:'查个股'}),{target:{value:'603378'}})
  const row = screen.getByRole('button',{name:/亚士/})
  expect(within(row).getByText('短线反弹')).toBeInTheDocument()
  fireEvent.click(row)
  expect(screen.getByText('等回落')).toBeInTheDocument()
})

it('shows the dated unavailable state without carrying over reference events', async () => {
  vi.spyOn(globalThis,'fetch').mockImplementation(async url => String(url).includes('day=')
    ? response({...base,date:base.today,mode:'unavailable'})
    : response({...base,date:referenceDay,mode:'reference',events:[
      {id:'event',symbol:'603378',name:'亚士',category:'disclosure',title:'盘后豁免',fact:'公告',
        next:'核对年报',timing:'盘后',source_url:'https://example.com/notice'},
    ]}))
  render(<MemoryRouter><STBrief/></MemoryRouter>)
  expect(await screen.findByText('盘后豁免')).toBeInTheDocument()
  fireEvent.change(screen.getByRole('combobox',{name:'交易日'}),{target:{value:base.today}})
  expect(await screen.findByText(/无可用快照/)).toBeInTheDocument()
  expect(screen.queryByText('盘后豁免')).not.toBeInTheDocument()
})
