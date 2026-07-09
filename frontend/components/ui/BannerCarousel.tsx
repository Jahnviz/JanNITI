'use client'

/**
 * BannerCarousel — full-width animated banner strip (JanNiti v2.0).
 *
 * Shows your poster images scrolling smoothly LEFT -> RIGHT in an infinite
 * loop across the top of the site. It reads images from /public/banners/:
 * just drop files named banner1.png, banner2.png ... banner8.png there
 * (any that are missing are skipped automatically — no broken images).
 *
 * Already wired into app/page.tsx. Pauses on hover, and respects the
 * accessibility panel's "Pause Animation" and OS reduced-motion.
 */

import { useEffect, useState } from 'react'

// Add/rename to match the files you put in /public/banners/
const CANDIDATES = [
  '/banners/banner1.png', '/banners/banner2.png', '/banners/banner3.png',
  '/banners/banner4.png', '/banners/banner5.png', '/banners/banner6.png',
  '/banners/banner7.png', '/banners/banner8.png',
]

export default function BannerCarousel() {
  const [images, setImages] = useState<string[]>([])

  // Keep only banner files that actually exist, so nothing shows broken.
  useEffect(() => {
    let cancelled = false
    Promise.all(
      CANDIDATES.map(
        (src) =>
          new Promise<string | null>((resolve) => {
            const img = new window.Image()
            img.onload = () => resolve(src)
            img.onerror = () => resolve(null)
            img.src = src
          }),
      ),
    ).then((res) => {
      if (!cancelled) setImages(res.filter((s): s is string => !!s))
    })
    return () => { cancelled = true }
  }, [])

  if (images.length === 0) {
    // Nothing dropped in /public/banners yet — show a friendly Indic strip.
    return (
      <div className="w-full bg-gradient-to-r from-safron-500 via-white to-green-600 py-1.5 text-center">
        <span className="rounded-full bg-white/90 px-4 py-1 text-xs font-semibold text-gray-800 shadow">
          🇮🇳 Add your poster images to <code>frontend/public/banners/</code> to show them here
        </span>
      </div>
    )
  }

  // Duplicate the list so the marquee loops seamlessly.
  const loop = [...images, ...images]

  return (
    <div className="banner-marquee group relative w-full overflow-hidden border-b border-safron-200 bg-gradient-to-b from-safron-50 to-white dark:from-gray-900 dark:to-gray-900">
      <div className="banner-track flex w-max gap-4 py-3">
        {loop.map((src, i) => (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            key={i}
            src={src}
            alt="JanNiti government scheme highlight"
            className="h-40 w-auto shrink-0 rounded-xl object-contain shadow-md sm:h-52 md:h-60"
            draggable={false}
          />
        ))}
      </div>
    </div>
  )
}
