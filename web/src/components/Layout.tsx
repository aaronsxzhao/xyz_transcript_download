import {useTrackReaderOrigin} from '../lib/readerReturn'
import { Outlet, useLocation } from 'react-router-dom'
import PageErrorBoundary from './PageErrorBoundary'
import { Suspense } from 'react'
import { Loader2 } from 'lucide-react'
import TopNav from './TopNav'
import {lazy} from 'react'
import {useStore} from '../lib/store'
const ProcessingPanel=lazy(()=>import('./ProcessingPanel'))
import { useAuth } from '../contexts/AuthContext'
import { ConnectionNoticeContext } from '../lib/connectionRecovery'

export default function Layout() {
  useTrackReaderOrigin()
  const { user, connectionError, retryConnection } = useAuth()
  const hasTasks = useStore(s =>
    s.jobs.length > 0 || s.uploadSessions.length > 0 || s.videoTasks.some(task => task.status !== 'discovered')
  )
  const {pathname}=useLocation()
  return (
    <ConnectionNoticeContext.Provider value={!!connectionError}><div className="app-shell flex flex-col bg-dark-bg overflow-hidden">
      {connectionError && <div role="alert" className="connection-notice shrink-0 flex flex-wrap items-center justify-center gap-x-3 gap-y-1 px-4 py-1 text-sm bg-dark-surface border-b border-dark-border text-gray-300">
        <span>{connectionError}</span><button className="underline px-2 py-1" onClick={retryConnection}>Retry connection</button>
      </div>}
      <TopNav />

      <main className="flex-1 min-h-0 overflow-auto">
        <div className="page-frame">
          <Suspense fallback={<div className="py-12 flex justify-center"><Loader2 className="animate-spin text-indigo-500" aria-label="Loading page" /></div>}>
            <PageErrorBoundary inline key={`${user?.id}:${pathname}`}><Outlet key={user?.id} /></PageErrorBoundary>
          </Suspense>
        </div>
      </main>

      {hasTasks&&<PageErrorBoundary inline><Suspense fallback={null}><ProcessingPanel key={user?.id}/></Suspense></PageErrorBoundary>}
    </div></ConnectionNoticeContext.Provider>
  )
}
