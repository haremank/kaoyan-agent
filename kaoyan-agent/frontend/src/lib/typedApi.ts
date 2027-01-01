import { QueryClient } from '@tanstack/react-query'
import createClient from 'openapi-fetch'
import type { paths } from '../api/generated/kaoyan-agent'
import { ky } from './client'

/** Shared TanStack Query client — tuned to prevent mobile focus request storms. */
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 60_000,
      gcTime: 5 * 60_000,
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
})

/** End-to-end typed fetch client reusing existing ky() auth & ALTCHA renewal. */
export const typedApi = createClient<paths>({
  baseUrl: '',
  fetch: (input: Request) => ky(input.url, {
    method: input.method,
    headers: input.headers,
    body: input.method === 'GET' || input.method === 'HEAD' ? undefined : input.body,
    signal: input.signal,
  }),
})
