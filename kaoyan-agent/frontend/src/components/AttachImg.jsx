// R50: 历史消息图片（带 X-Client-Id 取 blob）。
import React, { useEffect, useState } from 'react'
import { loadAttach } from '../lib/client'

function AttachImg({ id }) {
  const [url, setUrl] = useState(null)
  useEffect(() => {
    let on = true
    Promise.resolve(loadAttach(id)).then((u) => { if (on && u) setUrl(u) })
    return () => { on = false }
  }, [id])
  return url
    ? <img className="ky-msgimg" src={url} alt="我发的图片" loading="lazy" />
    : <span className="ky-img-skel" aria-hidden="true" />
}

export default AttachImg
