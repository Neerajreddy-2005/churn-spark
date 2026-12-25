import { Link } from 'react-router-dom'
import { PageHead } from '../components'
import { Mark } from '../icons'
import sample from '../sample-overview.json'
import { MonthView, type MonthData } from './Overview'

// Public and built into the site: it must work while Supabase is paused, so nothing here may call it.
export default function Sample() {
  return (
    <div className="shell public">
      <header className="topbar">
        <Link to="/login" className="wordmark" aria-label="Churn-Spark sign-in"><Mark />Churn-Spark</Link>
        <span className="spacer" />
        <Link to="/login" className="signin-link">Sign in</Link>
      </header>
      <main className="sheet" id="main">
        <div className="sheet-inner">
          <div className="page rise">
            <PageHead title="Sample results"
              meta="Saved results of a real pipeline run on IBM's public telecom sample. This is not live data, and no sign-in is needed." />
            <MonthView d={sample as MonthData} sample />
          </div>
        </div>
      </main>
    </div>
  )
}
