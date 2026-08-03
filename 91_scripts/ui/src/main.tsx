import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import SubmissionPortal from './SubmissionPortal'
import './styles.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>{window.location.pathname.startsWith('/submit') ? <SubmissionPortal /> : <App />}</React.StrictMode>,
)
