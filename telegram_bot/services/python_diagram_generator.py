"""Python-based diagram generator for creating visual diagrams from transcripts."""

import os
import tempfile
import textwrap
from collections.abc import Iterator
from contextlib import contextmanager

import matplotlib.pyplot as plt
import networkx as nx
import seaborn as sns
from loguru import logger
from matplotlib.axes import Axes
from matplotlib.figure import Figure

# Set matplotlib backend to Agg for headless environments
plt.switch_backend("Agg")

# Set style
plt.style.use("seaborn-v0_8")
sns.set_palette("husl")
# Show "$10 to $20" as written, not as a formula
plt.rcParams["text.parse_math"] = False

NODE_SIZES = {"database": 4500, "gateway": 4200, "external": 3800, "cache": 3500}

ENTITY_KEYWORDS = {
    "database": ("db", "database", "postgres", "mysql", "mongo"),
    "service": ("service", "api", "endpoint"),
    "cache": ("cache", "redis", "memcached"),
    "queue": ("queue", "kafka", "rabbitmq", "sqs"),
}


def _entity_color(entity: str) -> str:
    """Guess the color key of an entity from its name."""
    name = entity.lower()
    for color, keywords in ENTITY_KEYWORDS.items():
        if any(keyword in name for keyword in keywords):
            return color
    return "primary"


def _lay_out_tree(
    hierarchy: dict,
) -> tuple[list[str], list[tuple[int, int]], list[tuple[int, float]]]:
    """Return node labels, (parent, child) edges and (depth, row) positions.

    Each leaf takes one row, and a parent sits in the middle of its children.
    Equal names in different branches stay separate nodes.
    """
    labels: list[str] = []
    edges: list[tuple[int, int]] = []
    pos: list[tuple[int, float]] = []
    leaves = 0

    def add(label: str, children: object, depth: int) -> int:
        nonlocal leaves
        node = len(labels)
        labels.append(str(label))
        pos.append((depth, 0))
        child_nodes = add_all(children, depth + 1)
        edges.extend((node, child) for child in child_nodes)
        if child_nodes:
            row = (pos[child_nodes[0]][1] + pos[child_nodes[-1]][1]) / 2
        else:
            row = leaves
            leaves += 1
        pos[node] = (depth, row)
        return node

    def add_all(children: object, depth: int) -> list[int]:
        if isinstance(children, dict):
            return [add(label, below, depth) for label, below in children.items()]
        if isinstance(children, list):
            nodes = []
            for child in children:
                if isinstance(child, dict):
                    nodes.extend(add_all(child, depth))
                else:
                    nodes.append(add(child, None, depth))
            return nodes
        return [] if children in (None, "") else [add(str(children), None, depth)]

    add_all(hierarchy, 0)
    return labels, edges, pos


class PythonDiagramGenerator:
    """Python-based diagram generator using matplotlib, networkx, and PIL."""

    def __init__(self):
        """Initialize the diagram generator."""
        # Enhanced color scheme for meeting visualizations
        self.colors = {
            # Technical component colors
            "service": "#2196F3",  # Blue - services/microservices
            "database": "#4CAF50",  # Green - databases
            "api": "#FF9800",  # Orange - APIs
            "queue": "#9C27B0",  # Purple - message queues
            "cache": "#F44336",  # Red - cache layers
            "external": "#607D8B",  # Blue-grey - external services
            "gateway": "#795548",  # Brown - gateways/proxies
            # Legacy colors for backward compatibility
            "start": "#4CAF50",
            "process": "#2196F3",
            "decision": "#FF9800",
            "action": "#F44336",
            "end": "#9C27B0",
            "milestone": "#795548",
            "deadline": "#E91E63",
            "discussion": "#607D8B",
            "primary": "#4CAF50",
            "secondary": "#81C784",
            "accent": "#2E7D32",
            "background": "#ffffff",
            "text": "#212529",
            "border": "#e0e0e0",
            "relationship": "#3F51B5",
            "edge": "#666666",
        }

        # Figure settings
        self.figure_size = (19.2, 10.8)  # 1920x1080 at 100 DPI
        self.dpi = 100

    @contextmanager
    def _figure(self) -> Iterator[tuple[Figure, Axes]]:
        """Open an empty figure, and close it even if drawing fails."""
        fig, ax = plt.subplots(figsize=self.figure_size, dpi=self.dpi)
        fig.patch.set_facecolor(self.colors["background"])
        ax.set_facecolor(self.colors["background"])
        try:
            yield fig, ax
        finally:
            plt.close(fig)

    def _save(self, fig) -> str:
        """Write the figure to a PNG file and return the path."""
        fd, output_path = tempfile.mkstemp(prefix="diagram_", suffix=".png")
        os.close(fd)
        try:
            plt.tight_layout()
            plt.savefig(
                output_path,
                facecolor=self.colors["background"],
                edgecolor="none",
                bbox_inches="tight",
                dpi=self.dpi,
                format="png",
            )
        except Exception:
            os.remove(output_path)
            raise
        return output_path

    async def create_flowchart(
        self, nodes: list[dict], edges: list[tuple], title: str = "System Architecture"
    ) -> str:
        """Create a flowchart diagram optimized for system architecture visualization."""
        with self._figure() as (fig, ax):
            # Create directed graph
            G = nx.DiGraph()

            # Add nodes with attributes
            for node in nodes:
                G.add_node(
                    node["id"],
                    label=node["label"],
                    node_type=node.get("type", "service"),
                )

            # Add edges
            for edge in edges:
                G.add_edge(edge[0], edge[1], label=edge[2] if len(edge) > 2 else "")

            pos = nx.spring_layout(G, k=5, iterations=150, seed=42)

            node_types = [node_type for _, node_type in G.nodes(data="node_type")]
            node_colors = [
                self.colors.get(node_type, self.colors["service"])
                for node_type in node_types
            ]
            node_sizes = [NODE_SIZES.get(node_type, 4000) for node_type in node_types]

            # Draw nodes
            nx.draw_networkx_nodes(
                G, pos, node_color=node_colors, node_size=node_sizes, alpha=0.9, ax=ax
            )

            # Draw edges with improved styling
            nx.draw_networkx_edges(
                G,
                pos,
                edge_color=self.colors["edge"],
                arrows=True,
                arrowsize=20,
                arrowstyle="->",
                width=2,
                alpha=0.7,
                ax=ax,
                connectionstyle="arc3,rad=0.1",
            )

            labels = {
                node_id: label
                if len(label) <= 20
                else textwrap.fill(
                    label, 20, break_long_words=False, break_on_hyphens=False
                )
                for node_id, label in G.nodes(data="label")
            }

            nx.draw_networkx_labels(
                G,
                pos,
                labels,
                font_size=10,
                font_color="white",
                font_weight="bold",
                ax=ax,
                bbox={"boxstyle": "round,pad=0.3", "facecolor": "black", "alpha": 0.8},
            )

            # Draw edge labels
            edge_labels = nx.get_edge_attributes(G, "label")
            if edge_labels:
                nx.draw_networkx_edge_labels(
                    G,
                    pos,
                    edge_labels,
                    font_size=9,
                    font_color=self.colors["text"],
                    bbox={
                        "boxstyle": "round,pad=0.2",
                        "facecolor": "#f0f0f0",
                        "alpha": 0.9,
                    },
                    ax=ax,
                )

            # Add legend for node types
            legend_elements = []
            # Define better labels for technical components
            type_labels = {
                "service": "Service/API",
                "database": "Database",
                "cache": "Cache",
                "queue": "Message Queue",
                "external": "External Service",
                "gateway": "API Gateway",
                "api": "API Endpoint",
            }

            for node_type in sorted(set(node_types)):
                color = self.colors.get(node_type, self.colors["service"])
                label = type_labels.get(node_type, node_type.capitalize())
                legend_elements.append(
                    plt.Line2D(
                        [0],
                        [0],
                        marker="o",
                        color="w",
                        markerfacecolor=color,
                        markersize=12,
                        label=label,
                    )
                )

            if legend_elements:
                ax.legend(
                    handles=legend_elements,
                    loc="upper right",
                    bbox_to_anchor=(1.15, 1),
                    frameon=True,
                    fancybox=True,
                    shadow=True,
                )

            # Set title
            ax.set_title(
                title, fontsize=18, fontweight="bold", color=self.colors["text"], pad=25
            )
            ax.axis("off")

            output_path = self._save(fig)

            logger.info(f"Successfully created flowchart: {output_path}")
            return output_path

    async def create_relationship_diagram(
        self,
        entities: list[str],
        relationships: list[tuple],
        title: str = "System Dependencies",
    ) -> str:
        """Create a relationship/network diagram for technical dependencies and connections."""
        with self._figure() as (fig, ax):
            # Create directed graph for technical dependencies
            G = nx.DiGraph()

            # Add nodes
            G.add_nodes_from(entities)

            # Add edges with weights and relationship types
            edge_labels = {}
            for rel in relationships:
                if len(rel) >= 2:
                    weight = (
                        rel[2]
                        if len(rel) > 2 and isinstance(rel[2], int | float)
                        else 1
                    )
                    rel_type = rel[3] if len(rel) > 3 else ""
                    G.add_edge(rel[0], rel[1], weight=weight, rel_type=rel_type)
                    if rel_type:
                        edge_labels[(rel[0], rel[1])] = rel_type

            # Generate layout
            if len(G.nodes()) <= 10:
                pos = nx.spring_layout(G, k=3, iterations=100, seed=42)
            else:
                pos = nx.kamada_kawai_layout(G)

            # Calculate node sizes based on degree centrality
            centrality = nx.degree_centrality(G)
            node_sizes = [2500 + centrality[node] * 3000 for node in G.nodes()]

            # Color nodes based on technical entity type
            node_colors = [self.colors[_entity_color(entity)] for entity in entities]

            # Draw nodes
            nx.draw_networkx_nodes(
                G, pos, node_color=node_colors, node_size=node_sizes, alpha=0.9, ax=ax
            )

            # Draw edges with varying thickness based on weight
            edges = G.edges(data=True)
            widths = [edge[2].get("weight", 1) * 1.5 for edge in edges]

            nx.draw_networkx_edges(
                G,
                pos,
                width=widths,
                edge_color=self.colors["edge"],
                alpha=0.7,
                arrows=True,
                arrowsize=15,
                arrowstyle="->",
                ax=ax,
                connectionstyle="arc3,rad=0.1",
            )

            # Draw node labels
            labels = {
                entity: entity[:12] + "..." if len(entity) > 15 else entity
                for entity in entities
            }

            nx.draw_networkx_labels(
                G,
                pos,
                labels,
                font_size=9,
                font_color="white",
                font_weight="bold",
                ax=ax,
            )

            # Draw edge labels (relationship types)
            if edge_labels:
                nx.draw_networkx_edge_labels(
                    G,
                    pos,
                    edge_labels,
                    font_size=7,
                    font_color=self.colors["text"],
                    bbox={
                        "boxstyle": "round,pad=0.1",
                        "facecolor": "white",
                        "alpha": 0.8,
                    },
                    ax=ax,
                )

            # Set title
            ax.set_title(
                title, fontsize=18, fontweight="bold", color=self.colors["text"], pad=25
            )
            ax.axis("off")

            output_path = self._save(fig)

            logger.info(f"Successfully created relationship diagram: {output_path}")
            return output_path

    async def create_timeline_diagram(
        self, events: list[dict], title: str = "Timeline"
    ) -> str:
        """Create a timeline diagram for meeting events and milestones."""
        with self._figure() as (fig, ax):
            # Sort events by order if provided, otherwise use list order
            sorted_events = sorted(
                events, key=lambda x: x.get("order", events.index(x))
            )

            # Create timeline
            y_pos = 0.5
            x_positions = []
            labels = []
            colors = []

            for i, event in enumerate(sorted_events):
                x_pos = i / (len(sorted_events) - 1) if len(sorted_events) > 1 else 0.5
                x_positions.append(x_pos)
                labels.append(event["label"])

                # Color based on event type
                event_type = event.get("type", "discussion")
                colors.append(self.colors.get(event_type, self.colors["discussion"]))

            # Draw timeline line
            ax.plot(
                [0, 1],
                [y_pos, y_pos],
                color=self.colors["accent"],
                linewidth=6,
                alpha=0.8,
            )

            # Draw event points and labels
            for i, (x_pos, label, color) in enumerate(
                zip(x_positions, labels, colors, strict=False)
            ):
                # Draw point
                ax.scatter(
                    x_pos,
                    y_pos,
                    s=300,
                    color=color,
                    zorder=5,
                    alpha=0.9,
                    edgecolors="white",
                    linewidth=2,
                )

                # Draw label with better positioning
                y_offset = 0.15 if i % 2 == 0 else -0.15

                # Add timeframe information if available
                event = sorted_events[i]
                full_label = label
                if event.get("timeframe"):
                    full_label = f"{label}\n({event['timeframe']})"

                ax.annotate(
                    full_label,
                    (x_pos, y_pos),
                    xytext=(x_pos, y_pos + y_offset),
                    ha="center",
                    va="bottom" if y_offset > 0 else "top",
                    fontsize=10,
                    fontweight="bold",
                    color=self.colors["text"],
                    bbox={
                        "boxstyle": "round,pad=0.4",
                        "facecolor": color,
                        "alpha": 0.8,
                        "edgecolor": "white",
                        "linewidth": 1,
                    },
                    arrowprops={
                        "arrowstyle": "->",
                        "color": self.colors["accent"],
                        "alpha": 0.8,
                        "lw": 2,
                    },
                )

            # Add legend for event types
            legend_elements = []
            unique_types = {event.get("type", "discussion") for event in sorted_events}
            for event_type in sorted(unique_types):
                color = self.colors.get(event_type, self.colors["discussion"])
                legend_elements.append(
                    plt.Line2D(
                        [0],
                        [0],
                        marker="o",
                        color="w",
                        markerfacecolor=color,
                        markersize=12,
                        label=event_type.capitalize(),
                    )
                )

            if legend_elements:
                ax.legend(
                    handles=legend_elements, loc="upper left", bbox_to_anchor=(0, 1)
                )

            # Set title
            ax.set_title(
                title, fontsize=18, fontweight="bold", color=self.colors["text"], pad=25
            )

            # Clean up axes
            ax.set_xlim(-0.1, 1.1)
            ax.set_ylim(-0.1, 1.1)
            ax.axis("off")

            output_path = self._save(fig)

            logger.info(f"Successfully created timeline diagram: {output_path}")
            return output_path

    async def create_hierarchy_diagram(
        self, hierarchy: dict, title: str = "Hierarchy"
    ) -> str:
        """Create a tree diagram that grows from left to right."""
        with self._figure() as (fig, ax):
            labels, edges, pos = _lay_out_tree(hierarchy)
            for parent, child in edges:
                (x1, y1), (x2, y2) = pos[parent], pos[child]
                middle = (x1 + x2) / 2
                ax.plot(
                    [x1, middle, middle, x2],
                    [y1, y1, y2, y2],
                    color=self.colors["edge"],
                    linewidth=1.5,
                    zorder=1,
                )
            # Grow the image with the tree so that labels do not overlap
            rows = max(row for _, row in pos) + 1
            columns = max(depth for depth, _ in pos) + 1
            fig.set_size_inches(
                max(self.figure_size[0], columns * 3.8),
                max(self.figure_size[1], rows * 0.7),
            )
            for label, (depth, row) in zip(labels, pos, strict=True):
                color = plt.cm.Greens(max(0.15, 0.75 - depth * 0.2))
                ax.text(
                    depth,
                    row,
                    textwrap.fill(label, 30, max_lines=2, placeholder="…"),
                    ha="center",
                    va="center",
                    fontsize=12,
                    fontweight="bold",
                    color="white" if depth == 0 else self.colors["text"],
                    bbox={
                        "boxstyle": "round,pad=0.4",
                        "facecolor": color,
                        "edgecolor": self.colors["accent"],
                    },
                )
            ax.set_xlim(-0.5, columns - 0.5)
            ax.set_ylim(rows, -1)
            ax.set_title(
                title, fontsize=18, fontweight="bold", color=self.colors["text"], pad=25
            )
            ax.axis("off")
            output_path = self._save(fig)
            logger.info(f"Successfully created hierarchy diagram: {output_path}")
            return output_path

    async def create_simple_chart(
        self, data: dict, chart_type: str = "bar", title: str = "Chart"
    ) -> str:
        """Create a simple chart (bar, pie, etc.) for meeting data."""
        with self._figure() as (fig, ax):
            labels = list(data.keys())
            values = list(data.values())

            if chart_type == "pie":
                colors = sns.color_palette("husl", len(labels))
                _, _, autotexts = ax.pie(
                    values,
                    labels=labels,
                    autopct="%1.1f%%",
                    colors=colors,
                    startangle=90,
                )
                for autotext in autotexts:
                    autotext.set_color("white")
                    autotext.set_fontweight("bold")
                    autotext.set_fontsize(10)

            elif chart_type == "line":
                # Line chart for time series data
                colors = sns.color_palette("husl", 1)
                ax.plot(
                    labels,
                    values,
                    marker="o",
                    linewidth=3,
                    markersize=8,
                    color=colors[0],
                    alpha=0.8,
                )
                ax.grid(True, alpha=0.3)
                ax.set_xlabel("Categories", fontweight="bold", fontsize=12)
                ax.set_ylabel("Values", fontweight="bold", fontsize=12)
                plt.xticks(rotation=45, ha="right")

            else:  # bar chart
                colors = sns.color_palette("husl", len(labels))
                bars = ax.bar(labels, values, color=colors, alpha=0.8)

                # Add value labels on bars
                for bar in bars:
                    height = bar.get_height()
                    ax.text(
                        bar.get_x() + bar.get_width() / 2.0,
                        height,
                        f"{height:,.4f}".rstrip("0").rstrip("."),
                        ha="center",
                        va="bottom",
                        fontweight="bold",
                        fontsize=10,
                    )

                ax.set_xlabel("Categories", fontweight="bold", fontsize=12)
                ax.set_ylabel("Values", fontweight="bold", fontsize=12)
                ax.grid(True, alpha=0.3, axis="y")
                plt.xticks(rotation=45, ha="right")

            # Set title
            ax.set_title(
                title, fontsize=18, fontweight="bold", color=self.colors["text"], pad=25
            )

            output_path = self._save(fig)

            logger.info(f"Successfully created {chart_type} chart: {output_path}")
            return output_path
