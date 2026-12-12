// @vitest-environment jsdom
import {expect, it, vi, afterEach} from 'vitest'
import {mergeVideoTaskPair, useStore} from '../src/lib/store'
import {taskVisible} from '../src/lib/taskPreferences'
import {fetchGroupedLibraryPage} from '../src/lib/groupedLibraryPage'
import {groupLibrarySeries} from '../src/lib/librarySeries'
import {fetchLibrary, type LibraryItem, type VideoTask} from '../src/lib/api'
import {takeStartupRead} from '../src/lib/startupReads'
import {readerOrigin} from '../src/lib/readerReturn'
vi.mock('../src/lib/api', () => ({fetchLibrary:vi.fn()}))
afterEach(()=>{vi.resetAllMocks(); useStore.getState().reset(); delete window.__xyzStartupReads})

function* permutations<T>(items:T[]):Generator<T[]> {
  if(!items.length) yield []
  for(const item of items) for(const rest of permutations(items.filter(x=>x!==item))) yield [item,...rest]
}

it('converges on the latest server state even for updates inside one millisecond (#213, #214)',()=>{
  const tasks = ['pending','transcribing','failed','pending','success'].map((status,i)=>({
    id:'item',status,updated_at:'2026-11-12T00:00:00.12300'+i+'Z',
    message:'update '+i,progress:[0,37,37,0,100][i],task_dismissed:i===2,
  } as VideoTask))
  for(const sequence of permutations(tasks)){
    expect(sequence.reduce((a,b)=>mergeVideoTaskPair(a,b))).toMatchObject(tasks[4])
  }
})

it('never revives a removed job through an old snapshot or socket until account reset (#205, #213)',()=>{
  const store=useStore.getState()
  for (const status of ['pending','transcribing','failed','success','cancelled']){
    const t={id:'v',status,progress:12} as VideoTask
    const job={job_id:'p',status,progress:12,message:'',revision:12}
    store.removeVideoTask(t.id); store.removeJob(job.job_id)
    store.updateVideoTask(t); store.mergeVideoTasks([t]); store.updateJob(job); store.mergeJobs([job])
    expect(useStore.getState().videoTasks).toEqual([]);expect(useStore.getState().jobs).toEqual([])
    store.reset();store.updateVideoTask(t);store.updateJob(job)
    expect(useStore.getState().videoTasks).toHaveLength(1);expect(useStore.getState().jobs).toHaveLength(1)
  }
})

it('applies dismissal only to terminal attempts and gives the server priority (#205)',()=>{
  for(const status of ['pending','summarizing','cancelling','success','completed','failed','cancelled'])
    for(const saved of [false,true,null,undefined,0,1]) for (const local of [true,false]){
      const ids=new Set(local?['video:one']:[])
      const done=['success','completed','failed','cancelled'].includes(status)
      expect(taskVisible(status,'video:one',saved,ids)).toBe(!done||!(saved??local))
    }
})

const part=(n:number):LibraryItem=>({id:String(n),kind:'video',platform:'bilibili',source_url:'https://www.bilibili.com/video/BVgroup?p='+n,title:'Course · P'+n+'/11',source:'Course',status:'completed',date:''})
it('orders parts numerically and keeps equal titles from different sources separate (#216, #220)',()=>{
  for(const order of permutations([2,10,1,11])){
    const rows=groupLibrarySeries([...order.map(part),{...part(1),source_url:'https://www.bilibili.com/video/BVother?p=1',id:'x'}])
    expect(rows.map(r=>r.items.map(i=>i.id))).toEqual([['1','2','10','11'],['x']])
  }
})
it('does not expose any cursor that already looped within this window',async()=>{
  for(let size=1;size<=4;size++){
    vi.mocked(fetchLibrary).mockReset().mockImplementation(async(_,cursor)=>{
      const i=Number(cursor)
      return {items:[part(i+1),part(i+2)],next_cursor:String((i+1)%size)}
    })
    const result=await fetchGroupedLibraryPage('limit=12','0')
    expect(fetchLibrary).toHaveBeenCalledTimes(size)
    expect(result.next_cursor).toBeNull()
    expect(new Set(result.items.map(x=>x.id)).size).toBe(size+1)
  }
})

it('bootstrap reads are one-use and bound to exact session, origin and query (#272, #280)',async()=>{
  for(const token of ['one','two']) for(const origin of [location.origin,'https://other.invalid']) for(const q of ['1','2']){
    window.__xyzStartupReads=new Map([['/api/example?a=1&b=2',{token:'one',response:Promise.resolve({body:'{}',status:200,headers:new Headers()})}]])
    const url=origin+'/api/example?b=2&a='+q
    const hit=token==='one'&&origin===location.origin&&q==='1'
    expect(Boolean(await takeStartupRead(url,token))).toBe(hit)
    expect(await takeStartupRead(url,token)).toBeNull()
  }
})
it('reader origins preserve local filters and reject external jumps (#253, #275, #278)',()=>{
  for(const path of ['/','/library','/videos','/podcasts','/podcasts/show/episodes'])
    for (const suffix of ['','?q=中文%20text','?channel=a%2Fb#row']){
      expect(readerOrigin(path+suffix)).toBe(path+suffix)
      expect(readerOrigin('https://example.invalid'+path+suffix)).toBeNull()
      expect(readerOrigin('//example.invalid'+path+suffix)).toBeNull()
    }
})

it('keeps the default page cap for invalid saved limits',async()=>{
  for(const value of ['0','-1','Infinity','bad','0.125']){
    vi.mocked(fetchLibrary).mockReset().mockImplementation(async(_,cursor)=>{
      const n=Number(cursor || 0)
      return {items:[part(n+1),part(n+2)],next_cursor:String(n+1)}
    })
    const result=await fetchGroupedLibraryPage('limit='+value,'',undefined,Infinity)
    expect(fetchLibrary).toHaveBeenCalledTimes(5)
    expect(result.next_cursor).toBe('5')
  }
})
