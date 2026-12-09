import readerTypographyUrl from '../reader-typography.css?url'

let readerTypography: HTMLLinkElement | undefined

function loadReader<T>(load: () => Promise<T>) {
  if (!readerTypography) {
    const link = document.createElement('link')
    readerTypography = link
    link.rel = 'preload'
    link.as = 'style'
    link.href = readerTypographyUrl
    link.onload = () => {
      link.onload = null
      link.rel = 'stylesheet'
    }
    link.onerror = () => {
      link.remove()
      readerTypography = undefined
    }
    // A pending stylesheet can block paint in WebKit. Activate it after download.
    document.head.append(link)
  }
  return load()
}

const pages = {
  summaryExport: () => import('../pages/SummaryExport'),
  resetPassword: () => import('../pages/ResetPassword'),
  library: () => import('../pages/Library'),
  dashboard: () => import('../pages/Dashboard'),
  podcasts: () => import('../pages/Podcasts'),
  episodes: () => import('../pages/Episodes'),
  viewer: () => loadReader(() => import('../pages/Viewer')),
  videos: () => import('../pages/Videos'),
  videoViewer: () => loadReader(() => import('../pages/VideoViewer')),
  settings: () => import('../pages/Settings'),
  login: () => import('../pages/Login'),
}

export default pages

export function preloadPage(path: string) {
  const load = path.startsWith('/exports/summaries/') ? pages.summaryExport : path === '/library' ? pages.library : path.startsWith('/podcasts/') ? pages.episodes
    : path.startsWith('/viewer/') ? pages.viewer
    : path.startsWith('/videos/') ? pages.videoViewer
    : path === '/podcasts' ? pages.podcasts : path === '/videos' ? pages.videos
    : path === '/settings' ? pages.settings : path === '/login' ? pages.login : pages.dashboard
  void load().catch(() => { /* Navigation retains its normal load/error handling. */ })
}
