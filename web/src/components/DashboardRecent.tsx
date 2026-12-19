import {dashboardReturnPosition} from '../lib/dashboardReturn'
import {fetchGroupedLibraryPage} from '../lib/groupedLibraryPage'
import SeriesCard from './SeriesCard'
import {groupLibrarySeries} from '../lib/librarySeries'
import {useAppearance} from '../lib/theme'
import {useEffect, useRef, useState} from 'react'
import {Link} from 'react-router-dom'
import {RefreshCw} from 'lucide-react'
import {type LibraryPage} from '../lib/api'
import {CacheKeys, getCache, freshList, startListRead, useWarmCache} from '../lib/cache'
import {getAccountId} from '../lib/preferences'
import LoadError from './LoadError'
import NoteCard from './NoteCard'

type Kind = '' | 'podcast' | 'video' | 'article'
export default function DashboardRecent({revision}: {revision:number}) {
  const [kind, setKind] = useState<Kind>(()=>(dashboardReturnPosition()?.kind || '') as Kind)
  return <section className="dashboard-recent" aria-label="Recently added">
    <div className="dashboard-section-heading dashboard-recent-heading">
      <div className="dashboard-recent-title"><h2>Recently added</h2>
        <div className="dashboard-recent-filters" role="group" aria-label="Recent content type">
          {(['','podcast','video','article'] as const).map(value=><button key={value} data-kind={value} aria-pressed={kind===value} onClick={()=>setKind(value)}>{value===''?'All':value==='podcast'?'Podcasts':value==='video'?'Videos':'Articles'}</button>)}
        </div>
      </div>
      <Link to="/library" className="reader-action">View Library →</Link>
    </div>
    <RecentFeed key={kind} kind={kind} revision={revision}/>
  </section>
}

function RecentFeed({kind,revision}: {kind:Kind;revision:number}) {
  const {design} = useAppearance()
  const featured = design === 'editorial' && kind === ''
  const key=CacheKeys.RECENT_PAGE+kind
  const [page,setPage]=useState<LibraryPage>(()=>getCache(key)||{items:[],next_cursor:null})
  const [loading,setLoading]=useState(()=>!freshList(key)),[error,setError]=useState('')
  const restoreCount=useRef(dashboardReturnPosition()?.kind===kind ? dashboardReturnPosition()!.count : 0)
  const controller=useRef<AbortController>(),confirmed=useRef(false),failedCursor=useRef('')
  useWarmCache<LibraryPage>(key,value=>{if(!confirmed.current)setPage(value)})
  async function load(cursor='',restore=false) {
    if(cursor && controller.current)return
    controller.current?.abort()
    const request=new AbortController(),owner=getAccountId()
    const save=startListRead()
    controller.current=request
    const current=()=>controller.current===request && !request.signal.aborted && owner===getAccountId()
    setLoading(true);setError('')
    try {
      const filters=new URLSearchParams({limit:'12',sort:'newest',status:'completed',...(kind?{kind}:{})}).toString()
      const result=await fetchGroupedLibraryPage(filters,cursor,request.signal,restore?restoreCount.current:0)
      if(!current())return
      result.items=result.items.filter(item=>item.status==='completed')
      confirmed.current=true
      const next=cursor?{...result,items:[...new Map([...page.items,...result.items].map(item=>[item.kind+':'+item.id,item])).values()]}:result
      setPage(next)
      save(key,next,owner)
    } catch(reason) {
      if(current()){failedCursor.current=cursor;setError(reason instanceof Error?reason.message:'Cannot load recent content')}
    } finally {
      if(current()){controller.current=undefined;setLoading(false)}
    }
  }
  useEffect(()=>{
    const cached=freshList<LibraryPage>(key)
    if(revision || !cached || cached.items.length < restoreCount.current) void load('',true)
    else setLoading(false)
    return()=>controller.current?.abort()
  },[revision])
  const groups=groupLibrarySeries(page.items)
  const hasFeature=featured && groups[0] && !groups[0].series
  const card=(group:typeof groups[number],index:number)=>group.series?<SeriesCard key={group.key} group={group} priority={index===0}/>:<NoteCard key={group.key} item={group.items[0]} priority={index===0} featured={featured&&index===0}/>
  return <>
    <div className="dashboard-recent-status" data-recent-count={page.items.length}>
      <span role="status">{loading?'Updating…':`${groups.length} ${groups.length===1?'title':'titles'} · ${page.items.length} notes loaded${page.next_cursor?' · More available':''}`} · Saved content, newest first</span>
      <button className="reader-action reader-action-icon" aria-label="Refresh recent content" disabled={loading} onClick={()=>void load()}><RefreshCw size={16} className={loading?'animate-spin':''}/></button>
    </div>
    {error&&<LoadError message={error} onRetry={()=>void load(failedCursor.current,!failedCursor.current)}/>}
    {hasFeature && card(groups[0],0)}
    <div className="dashboard-recent-notes" aria-busy={loading}>{(hasFeature ? groups.slice(1) : groups).map((group,index)=>card(group,index+(hasFeature?1:0)))}</div>
    {!page.items.length&&!error&&!loading&&<p className="text-sm text-gray-400">No saved {kind==='article'?'articles':kind==='podcast'?'podcast summaries':kind==='video'?'video notes':'content'} yet.</p>}
    {page.next_cursor&&<div className="dashboard-recent-more"><button className="ui-button" disabled={loading} onClick={()=>void load(page.next_cursor!)}>{loading?'Loading…':'Load more'}</button></div>}
  </>
}
