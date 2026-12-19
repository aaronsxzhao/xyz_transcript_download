// @vitest-environment jsdom
import {beforeEach,expect,it,vi} from 'vitest'
import {clearCache,getCache,setCache,invalidateForMutation,expireLists,startListRead,freshList} from '../src/lib/cache'
beforeEach(()=>{localStorage.clear();sessionStorage.clear();clearCache()})
it('keeps bulky bodies out of synchronous localStorage and bounds entry count',()=>{
  for(let i=0;i<100;i++)setCache(`summary_${i}`,{text:'A note '.repeat(100)})
  expect(Object.keys(localStorage).filter(key=>key.startsWith('xyz_cache_'))).toEqual([])
  expect(getCache('summary_0')).toBeNull()
  expect(getCache('summary_99')).not.toBeNull()
})
it('bounds bytes and invalidates only related content',()=>{
  setCache('summary_oversized','x'.repeat(2*1024*1024))
  expect(getCache('summary_oversized')).toBeNull()
  setCache('summary_a','Podcast');setCache('video_note_b','Video')
  invalidateForMutation('/api/video-notes/tasks/b')
  expect(getCache('video_note_b')).toBeNull()
  expect(getCache('summary_a')).toBe('Podcast')
})
it('keeps saved settings during read-only provider probes and invalidates an actual save',()=>{
  setCache('settings',{llm_model:'selected'})
  for(const probe of ['models','model-options','test-llm','test-transcription']){
    invalidateForMutation('/api/settings/'+probe)
    expect(getCache('settings')).toEqual({llm_model:'selected'})
  }
  invalidateForMutation('/api/settings')
  expect(getCache('settings')).toBeNull()
})

it('clears memory even when browser storage cannot be accessed',()=>{
 setCache('summary_denied','Old note')
 const denied=vi.spyOn(window,'localStorage','get').mockImplementation(()=>{throw new DOMException('Storage denied','SecurityError')})
 try {
  expect(()=>clearCache()).not.toThrow()
 } finally {denied.mockRestore()}
 expect(getCache('summary_denied')).toBeNull()
})

it('only reuses recent confirmed lists for this account and ignores late writes',()=>{
  const key='library_page:abc'
  const page={items:['saved']}
  const clock=vi.spyOn(Date,'now').mockReturnValue(100000)
  try {
    setCache(key,page)
    expect(freshList(key)).toBeNull()
    const save=startListRead()
    save(key,page,'local')
    expect(freshList(key)).toEqual(page)
    localStorage.setItem('xyz_user',JSON.stringify({id:'another'}))
    expect(freshList(key)).toBeNull()
    localStorage.clear()
    clock.mockReturnValue(130000)
    expect(freshList(key)).toBeNull()
    expect(getCache(key)).toEqual(page)
    expireLists()
    save(key,{items:['stale']},'local')
    expect(getCache(key)).toEqual(page)
    expect(freshList(key,60000)).toBeNull()
  } finally {clock.mockRestore()}
})

it('invalidates exact video ids and shared lists but preserves unrelated bodies and upload chunks',()=>{
  for(const key of ['video_note_one','video_note_one2','video_channels','library_page:sources','stats'])setCache(key,key)
  invalidateForMutation('/api/video-notes/upload/chunk')
  expect(getCache('video_note_one')).toBe('video_note_one')
  expect(getCache('stats')).toBe('stats')
  invalidateForMutation('/api/video-notes/tasks/one/retry')
  for(const key of ['video_note_one','video_channels','library_page:sources','stats'])expect(getCache(key)).toBeNull()
  expect(getCache('video_note_one2')).toBe('video_note_one2')
  invalidateForMutation('/api/video-notes/channels/all')
  expect(getCache('video_note_one2')).toBeNull()
})
