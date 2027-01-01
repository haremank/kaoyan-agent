// R50: 联网兜底配图。
import React from 'react'
import { _safeUrl } from '../lib/client'

// 联网兜底配图（真实图片 URL 直出，懒加载 + 失败隐藏）
function WebImages({ images }) {
  if (!images || !images.length) return null
  return (
    <div className="ky-webimgs">
      {images.map((im, i) => (
        <figure key={i} className="ky-webimg">
          <img src={_safeUrl(im.image)} alt={im.title || '配图'} loading="lazy"
               onError={e => { e.currentTarget.closest('figure').style.display = 'none' }} />
          {im.title && <figcaption>{im.title.slice(0, 40)}</figcaption>}
        </figure>
      ))}
    </div>
  )
}

export default React.memo(WebImages)
