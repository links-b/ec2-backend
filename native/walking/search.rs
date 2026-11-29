use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::slice;
use std::time::{Duration, Instant};

#[repr(C)]
pub struct Boundary {
    node: i32,
    cost: f64,
}

#[repr(C)]
pub struct Request {
    nodes: *const [i32; 2],
    node_count: usize,
    adjacency: *const i32,
    adjacency_count: usize,
    offsets: *const u64,
    starts: *const Boundary,
    start_count: usize,
    ends: *const Boundary,
    end_count: usize,
    target: [f64; 2],
    metres: [f64; 2],
    cost_limit: f64,
    expansion_limit: usize,
    budget_ns: u64,
}

#[repr(C)]
pub struct Output {
    path: *mut i32,
    capacity: usize,
    count: usize,
    cost: f64,
}

#[derive(Copy, Clone, PartialEq)]
struct Item {
    estimate: f64,
    cost: f64,
    node: i32,
}

impl Eq for Item {}

impl Ord for Item {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .estimate
            .total_cmp(&self.estimate)
            .then_with(|| other.cost.total_cmp(&self.cost))
            .then_with(|| other.node.cmp(&self.node))
    }
}

impl PartialOrd for Item {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

struct Visit {
    previous: Option<i32>,
    cost: f64,
}

fn distance(a: [f64; 2], b: [f64; 2], metres: [f64; 2]) -> f64 {
    let x = (a[0] - b[0]) * metres[0];
    let y = (a[1] - b[1]) * metres[1];
    (x * x + y * y).sqrt()
}

fn point(nodes: &[[i32; 2]], vertex: i32) -> Option<[f64; 2]> {
    nodes
        .get(vertex as usize)
        .map(|p| [p[0] as f64 / 10_000_000.0, p[1] as f64 / 10_000_000.0])
}

const NO_PATH: i32 = 0;
const FOUND: i32 = 1;
const LIMITED: i32 = 2;
const BAD_GRAPH: i32 = 3;

fn search(
    request: &Request,
    nodes: &[[i32; 2]],
    adjacency: &[i32],
    offsets: &[u64],
    starts: &[Boundary],
    ends: &[Boundary],
    path: &mut [i32],
) -> Result<(usize, f64), i32> {
    let began = Instant::now();
    let budget = Duration::from_nanos(request.budget_ns);
    let ends: HashMap<_, _> = ends.iter().map(|p| (p.node, p.cost)).collect();
    let mut queue = BinaryHeap::new();
    let mut visits = HashMap::new();
    for entry in starts {
        let p = point(nodes, entry.node).ok_or(BAD_GRAPH)?;
        visits.insert(
            entry.node,
            Visit {
                previous: None,
                cost: entry.cost,
            },
        );
        queue.push(Item {
            estimate: entry.cost + distance(p, request.target, request.metres),
            cost: entry.cost,
            node: entry.node,
        });
    }

    let mut best_cost = request.cost_limit;
    let mut best_end = None;
    let mut expansions = 0;
    while let Some(item) = queue.pop() {
        if item.estimate >= best_cost {
            break;
        }
        if item.cost > visits.get(&item.node).ok_or(BAD_GRAPH)?.cost {
            continue;
        }
        if let Some(last) = ends.get(&item.node) {
            let total = item.cost + last;
            if total < best_cost {
                best_cost = total;
                best_end = Some(item.node);
            }
        }
        expansions += 1;
        if expansions > request.expansion_limit
            || (expansions % 128 == 0 && began.elapsed() > budget)
        {
            return Err(LIMITED);
        }

        let index = item.node as usize;
        let origin = point(nodes, item.node).ok_or(BAD_GRAPH)?;
        let neighbors = adjacency
            .get(offsets[index] as usize..offsets[index + 1] as usize)
            .ok_or(BAD_GRAPH)?;
        for &neighbor in neighbors {
            let target = point(nodes, neighbor).ok_or(BAD_GRAPH)?;
            let total = item.cost + distance(origin, target, request.metres);
            if total >= visits.get(&neighbor).map_or(best_cost, |visit| visit.cost) {
                continue;
            }
            let estimate = total + distance(target, request.target, request.metres);
            if estimate < best_cost {
                visits.insert(
                    neighbor,
                    Visit {
                        previous: Some(item.node),
                        cost: total,
                    },
                );
                queue.push(Item {
                    estimate,
                    cost: total,
                    node: neighbor,
                });
            }
        }
    }

    let count = write_path(best_end.ok_or(NO_PATH)?, &visits, path)?;
    Ok((count, best_cost))
}

fn write_path(
    mut vertex: i32,
    visits: &HashMap<i32, Visit>,
    path: &mut [i32],
) -> Result<usize, i32> {
    for (index, slot) in path.iter_mut().enumerate() {
        *slot = vertex;
        match visits.get(&vertex).ok_or(BAD_GRAPH)?.previous {
            Some(previous) => vertex = previous,
            None => return Ok(index + 1),
        }
    }
    Err(LIMITED)
}

// The Python caller owns the correctly typed, contiguous buffers for the
// duration of this call. All graph-driven offsets are checked before use.
#[no_mangle]
pub unsafe extern "C" fn tokyo_walking_astar(request: *const Request, output: *mut Output) -> i32 {
    let request = &*request;
    let output = &mut *output;
    match search(
        request,
        slice::from_raw_parts(request.nodes, request.node_count),
        slice::from_raw_parts(request.adjacency, request.adjacency_count),
        slice::from_raw_parts(request.offsets, request.node_count + 1),
        slice::from_raw_parts(request.starts, request.start_count),
        slice::from_raw_parts(request.ends, request.end_count),
        slice::from_raw_parts_mut(output.path, output.capacity),
    ) {
        Ok((count, cost)) => {
            output.count = count;
            output.cost = cost;
            FOUND
        }
        Err(code) => code,
    }
}

type Segment = [[i32; 2]; 2];

#[repr(C)]
pub struct Explore {
    nodes: *const [i32; 2],
    node_count: usize,
    adjacency: *const i32,
    adjacency_count: usize,
    offsets: *const u64,
    blocked: *const Segment,
    blocked_count: usize,
    start: i32,
    end: i32,
    metres: [f64; 2],
    cost_limit: f64,
    stop_after: f64,
    expansion_limit: usize,
    budget_ns: u64,
    expansions: usize,
}

fn explore(
    request: &mut Explore,
    nodes: &[[i32; 2]],
    adjacency: &[i32],
    offsets: &[u64],
    blocked: &[Segment],
    path: &mut [i32],
) -> Result<(usize, f64), i32> {
    let began = Instant::now();
    let budget = Duration::from_nanos(request.budget_ns);
    let blocked: HashSet<_> = blocked.iter().copied().collect();
    let target = point(nodes, request.end).ok_or(BAD_GRAPH)?;
    let origin = point(nodes, request.start).ok_or(BAD_GRAPH)?;
    let mut queue = BinaryHeap::from([Item {
        estimate: distance(origin, target, request.metres),
        cost: 0.0,
        node: request.start,
    }]);
    let mut visits = HashMap::from([(
        request.start,
        Visit {
            previous: None,
            cost: 0.0,
        },
    )]);

    while let Some(item) = queue.pop() {
        if item.estimate > request.cost_limit {
            break;
        }
        if item.cost > visits.get(&item.node).ok_or(BAD_GRAPH)?.cost {
            continue;
        }
        if item.node == request.end || item.cost >= request.stop_after {
            let count = write_path(item.node, &visits, path)?;
            return Ok((count, item.cost));
        }
        if request.expansions >= request.expansion_limit || began.elapsed() >= budget {
            return Err(LIMITED);
        }
        request.expansions += 1;

        let index = item.node as usize;
        let origin = point(nodes, item.node).ok_or(BAD_GRAPH)?;
        let neighbors = adjacency
            .get(offsets[index] as usize..offsets[index + 1] as usize)
            .ok_or(BAD_GRAPH)?;
        for &neighbor in neighbors {
            let next = point(nodes, neighbor).ok_or(BAD_GRAPH)?;
            if !blocked.is_empty() {
                let mut segment = [nodes[index], nodes[neighbor as usize]];
                segment.sort_unstable();
                if blocked.contains(&segment) {
                    continue;
                }
            }
            let total = item.cost + distance(origin, next, request.metres);
            if total
                >= visits
                    .get(&neighbor)
                    .map_or(f64::INFINITY, |visit| visit.cost)
            {
                continue;
            }
            let estimate = total + distance(next, target, request.metres);
            if estimate <= request.cost_limit {
                visits.insert(
                    neighbor,
                    Visit {
                        previous: Some(item.node),
                        cost: total,
                    },
                );
                queue.push(Item {
                    estimate,
                    cost: total,
                    node: neighbor,
                });
            }
        }
    }
    Err(NO_PATH)
}

// All buffers are owned by the Python caller for the duration of the call.
#[no_mangle]
pub unsafe extern "C" fn tokyo_walking_explore(request: *mut Explore, output: *mut Output) -> i32 {
    let request = &mut *request;
    let output = &mut *output;
    match explore(
        request,
        slice::from_raw_parts(request.nodes, request.node_count),
        slice::from_raw_parts(request.adjacency, request.adjacency_count),
        slice::from_raw_parts(request.offsets, request.node_count + 1),
        slice::from_raw_parts(request.blocked, request.blocked_count),
        slice::from_raw_parts_mut(output.path, output.capacity),
    ) {
        Ok((count, cost)) => {
            output.count = count;
            output.cost = cost;
            FOUND
        }
        Err(code) => code,
    }
}
