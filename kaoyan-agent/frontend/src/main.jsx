import React from 'react'
import ReactDOM from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from './lib/typedApi'
import App from './App.jsx'
import './styles.css'
import './styles/art-r51-motion.css'
import './styles/art-r51-visual.css'
import './styles/art-r52-polish.css'

ReactDOM.createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={queryClient}>
    <App />
  </QueryClientProvider>
)
