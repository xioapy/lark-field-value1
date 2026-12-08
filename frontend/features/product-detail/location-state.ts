'use client'

import { useSyncExternalStore } from 'react'

const changeEvent = 'product-detail-location-change'
export const designSourceStoragePrefix = 'parameter-template-source:'

function subscribe(update: () => void) {
  window.addEventListener('popstate', update)
  window.addEventListener(changeEvent, update)
  return () => {
    window.removeEventListener('popstate', update)
    window.removeEventListener(changeEvent, update)
  }
}

export function useProductDetailSearch() {
  return useSyncExternalStore(subscribe, () => window.location.search, () => '')
}

export function updateProductDetailSearch(values: Record<string, string | null>, replace = false) {
  const url = new URL(window.location.href)
  for (const [key, value] of Object.entries(values)) {
    if (value) url.searchParams.set(key, value)
    else url.searchParams.delete(key)
  }
  if (url.href === window.location.href) return
  if (replace) window.history.replaceState(null, '', url)
  else window.history.pushState(null, '', url)
  window.dispatchEvent(new Event(changeEvent))
}
