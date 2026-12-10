export type DiffOpType = 'equal' | 'delete' | 'insert'

export interface DiffHunk {
  type: DiffOpType
  line: string
}

export type SideDiffCellType = 'equal' | 'delete' | 'insert' | 'gap'

export interface SideBySideRow {
  leftLineNo: number | null
  leftText: string
  leftType: SideDiffCellType
  rightLineNo: number | null
  rightText: string
  rightType: SideDiffCellType
}

export interface SideBySideDiffResult {
  rows: SideBySideRow[]
  adds: number
  dels: number
}

function backtrack(trace: number[][], a: string[], b: string[], max: number): DiffHunk[] {
  const result: DiffHunk[] = []
  let x = a.length
  let y = b.length

  for (let d = trace.length - 1; d >= 0; d -= 1) {
    const v = trace[d]
    const k = x - y
    const prevK = k === -d || (k !== d && v[k - 1 + max] < v[k + 1 + max]) ? k + 1 : k - 1
    const prevX = v[prevK + max]
    const prevY = prevX - prevK

    while (x > prevX && y > prevY) {
      result.unshift({ type: 'equal', line: a[x - 1] })
      x -= 1
      y -= 1
    }

    if (d > 0) {
      if (x > prevX) {
        result.unshift({ type: 'delete', line: a[x - 1] })
        x -= 1
      } else {
        result.unshift({ type: 'insert', line: b[y - 1] })
        y -= 1
      }
    }
  }

  return result
}

/** Line-level Myers shortest-edit-script diff. */
export function myersDiffLines(a: string[], b: string[]): DiffHunk[] {
  const m = a.length
  const n = b.length
  const max = m + n
  if (max === 0) return []
  const v = new Array<number>(2 * max + 1).fill(0)
  const trace: number[][] = []

  for (let d = 0; d <= max; d += 1) {
    trace.push([...v])
    for (let k = -d; k <= d; k += 2) {
      let x =
        k === -d || (k !== d && v[k - 1 + max] < v[k + 1 + max])
          ? v[k + 1 + max]
          : v[k - 1 + max] + 1
      let y = x - k
      while (x < m && y < n && a[x] === b[y]) {
        x += 1
        y += 1
      }
      v[k + max] = x
      if (x >= m && y >= n) return backtrack(trace, a, b, max)
    }
  }

  return backtrack(trace, a, b, max)
}

export function buildSideBySideDiff(oldText: string, newText: string): SideBySideDiffResult {
  const oldLines = String(oldText ?? '').split('\n')
  const newLines = String(newText ?? '').split('\n')
  const hunks = myersDiffLines(oldLines, newLines)

  const rows: SideBySideRow[] = []
  let adds = 0
  let dels = 0
  let leftLine = 1
  let rightLine = 1

  for (const hunk of hunks) {
    if (hunk.type === 'equal') {
      rows.push({
        leftLineNo: leftLine++,
        leftText: hunk.line,
        leftType: 'equal',
        rightLineNo: rightLine++,
        rightText: hunk.line,
        rightType: 'equal',
      })
    } else if (hunk.type === 'delete') {
      rows.push({
        leftLineNo: leftLine++,
        leftText: hunk.line,
        leftType: 'delete',
        rightLineNo: null,
        rightText: '',
        rightType: 'gap',
      })
      dels += 1
    } else {
      rows.push({
        leftLineNo: null,
        leftText: '',
        leftType: 'gap',
        rightLineNo: rightLine++,
        rightText: hunk.line,
        rightType: 'insert',
      })
      adds += 1
    }
  }

  return { rows, adds, dels }
}
