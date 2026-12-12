import {fetchLibrary, type LibraryPage} from './api'
import {groupLibrarySeries} from './librarySeries'
import {getAccountId} from './preferences'

/** Fill collapsed series pages, or revalidate a previously loaded dashboard window.
 * Default reads stay capped at five; restored windows add only their saved page count. */
export async function fetchGroupedLibraryPage(filters:string, cursor='', signal?:AbortSignal, minimum=0):Promise<LibraryPage> {
  const limit = Number(new URLSearchParams(filters).get('limit'))
  const target = Number.isSafeInteger(limit) && limit > 0 ? limit : 40
  if (!Number.isSafeInteger(minimum) || minimum < 0) minimum = 0
  const owner=getAccountId(), seen=new Set<string>()
  const items = new Map<string,LibraryPage['items'][number]>()
  let result:LibraryPage={items:[],next_cursor:cursor||null}
  for(let reads=0;reads<5+Math.ceil(minimum/target);reads++) {
    signal?.throwIfAborted()
    if(owner!==getAccountId())throw new Error('Account changed')
    const page=await fetchLibrary(filters,cursor,signal)
    signal?.throwIfAborted()
    if(owner!==getAccountId())throw new Error('Account changed')
    if(!Array.isArray(page.items))throw new Error('Cannot load saved content')
    for (const item of page.items) items.set(item.kind+':'+item.id,item)
    result={...page,items:[...items.values()]}
    // Do not hand a looping provider cursor back to the Load more button.
    if(!page.next_cursor||page.next_cursor===cursor||seen.has(page.next_cursor))return {...result,next_cursor:null}
    const groups=groupLibrarySeries(result.items)
    if(result.items.length>=minimum && (groups.length>=target||groups.length===result.items.length))break
    seen.add(cursor);cursor=page.next_cursor
  }
  return result
}
