import {useState} from 'react'
import './ArticleMedia.css'

export function articleMediaKind(href:string):'video'|'audio'|'image'|null {
  try {
    const url=new URL(href)
    if(url.protocol!=='https:'||url.username||url.password||url.port)return null
    const path=url.pathname.toLowerCase()
    if(/\.(mp4|webm|ogv|mov)$/.test(path))return 'video'
    if(/\.(mp3|m4a|ogg|wav)$/.test(path))return 'audio'
    if(/\.gif$/.test(path))return 'image'
  } catch { /* Unsupported destinations remain source links. */ }
  return null
}

// The X adapter emits these labels even when a clip shares a paragraph
// with prose, or the original article is quoted in a saved video note.
export function renderXMedia(href:string, label:string, key?:number) {
  if(label!=='Animation' && label!=='Article video')return null
  const kind=articleMediaKind(href)
  if((kind!=='video' && kind!=='image') || new URL(href).hostname!=='video.twimg.com')return null
  return <ArticleMedia key={key ?? href} href={href} label={label} kind={kind} inline/>
}

export function ArticleMedia({href,label,kind,inline=false}:{href:string;label:string;kind:'video'|'audio'|'image';inline?:boolean}) {
  const [failed,setFailed]=useState(false)
  const animation=label==='Animation' && kind==='video' && new URL(href).hostname==='video.twimg.com'
  const Wrapper=inline?'span':'figure'
  const Caption=inline?'span':'figcaption'
  return <Wrapper className="article-native-media">
    {kind==='video'?<video src={href} controls playsInline preload="metadata" aria-label={label}
      muted={animation} loop={animation} autoPlay={animation && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches}
      onError={()=>setFailed(true)}/>:
     kind==='audio'?<audio src={href} controls preload="none" aria-label={label} onError={()=>setFailed(true)}/>:
     <img src={href} alt={label} loading="lazy" onError={()=>setFailed(true)}/>}
    {failed&&<span role="status">This media could not load. Open the original below.</span>}
    <Caption><a href={href} target="_blank" rel="noopener noreferrer">{label} ↗</a></Caption>
  </Wrapper>
}
