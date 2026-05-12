import json
import re
from typing import List, Dict, Optional
from dataclasses import dataclass

@dataclass
class ToTNode:
    id: str
    depth: int
    thought: str
    evidence: str                    # Must quote real code
    grounding_score: float
    reflection: str
    children: List['ToTNode'] = None

    def __post_init__(self):
        if self.children is None:
            self.children = []

class StrictToTPipeline:
    def __init__(self, claude_caller):
        self.call_claude = claude_caller
        self.max_depth = 5
        self.branch_factor = 3
        self.tree: List[ToTNode] = []

    def call(self, prompt: str) -> str:
        print(f"\n[Depth {self.current_depth}] Sending to Claude...")
        response = self.call_claude(prompt)
        print(f"Received {len(response)} characters\n")
        return response

    def parse_structured(self, text: str) -> List[Dict]:
        """Force Claude to return parseable output"""
        try:
            # Try to extract JSON
            match = re.search(r'```json\s*(.+?)\s*```', text, re.DOTALL)
            if match:
                return json.loads(match.group(1))
            # Fallback: raw JSON
            return json.loads(text)
        except:
            # Very basic fallback parser
            thoughts = []
            for i in range(1, 4):
                thought_match = re.search(f'THOUGHT {i}.*?Thought:(.+?)(?=Evidence:|$)', text, re.DOTALL)
                evidence_match = re.search(f'Evidence:(.+?)(?=Grounding:|$)', text, re.DOTALL)
                if thought_match:
                    thoughts.append({
                        "thought": thought_match.group(1).strip(),
                        "evidence": evidence_match.group(1).strip() if evidence_match else "",
                        "grounding_score": 6.0
                    })
            return thoughts

    def run(self, codebase: str, query: str):
        self.current_depth = 0
        self.tree.clear()

        root = ToTNode(id="0", depth=0, thought=query, evidence="Root query", grounding_score=10.0, reflection="")
        self.tree.append(root)

        self.expand_node(root, codebase)

        self.generate_final_report()

    def expand_node(self, node: ToTNode, codebase: str):
        if node.depth >= self.max_depth:
            return

        self.current_depth = node.depth + 1

        prompt = f"""
You are executing STRICT Tree of Thoughts. Follow the format EXACTLY.

Current Path: {node.id} - {node.thought}

Codebase Context:
{codebase[:12000]}

Generate exactly {self.branch_factor} thoughts.

Return ONLY valid JSON array:
[
  {{
    "thought": "...",
    "evidence": "Exact code quote or 'No direct evidence found'",
    "grounding_score": 8.5
  }}
]

Do not add any extra text.
"""

        response = self.call(prompt)
        candidates = self.parse_structured(response)

        for i, cand in enumerate(candidates[:self.branch_factor]):
            child = ToTNode(
                id=f"{node.id}.{i+1}",
                depth=node.depth + 1,
                thought=cand.get("thought", ""),
                evidence=cand.get("evidence", ""),
                grounding_score=cand.get("grounding_score", 5.0),
                reflection=self.do_reflection(cand.get("thought", ""), codebase)
            )
            node.children.append(child)
            self.tree.append(child)

            # DFS on best branch
            if i == 0:   # Best scoring branch first
                self.expand_node(child, codebase)

    def do_reflection(self, thought: str, codebase: str) -> str:
        prompt = f"""
Thought: {thought}

Reflect in 2 sentences max:
1. Is this grounded in actual code?
2. Any hallucination risk?
"""
        return self.call(prompt)[:400]

    def generate_final_report(self):
        print("\n" + "="*80)
        print("FINAL STRICT ToT REPORT")
        print("="*80)

        sorted_findings = sorted(self.tree, key=lambda x: x.grounding_score, reverse=True)

        for node in sorted_findings[:20]:
            print(f"\n[{node.id}] Score: {node.grounding_score:.1f} | Depth: {node.depth}")
            print(f"Thought: {node.thought[:150]}")
            if node.evidence:
                print(f"Evidence: {node.evidence[:200]}...")
            if node.reflection:
                print(f"Reflection: {node.reflection}")

# ====================== USAGE ======================

def claude_caller(prompt: str) -> str:
    """Replace with your actual Claude call"""
    print("\n=== PROMPT TO CLAUDE ===")
    print(prompt[:600] + "..." if len(prompt) > 600 else prompt)
    response = input("\nPaste Claude's full response: ")
    return response

if __name__ == "__main__":
    pipeline = StrictToTPipeline(claude_caller)
    
    codebase = """Paste your full codebase or key files here"""
    
    pipeline.run(codebase, "Find all bugs, security issues, memory leaks, race conditions, and unsafe P/Invoke patterns")
